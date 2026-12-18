"""ARQ background worker and durable retry processor for webhook events."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from arq import Retry
from arq.connections import ArqRedis, RedisSettings
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.automation.auto_post import AutoPostAutomation
from app.automation.comment_to_dm import CommentToDMAutomation
from app.automation.messenger_bot import MessengerBotService
from app.config import Settings, get_settings
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base, JobStatus, ScheduledJob
from app.db.repository import AutomationRepository
from app.integrations.google_sheets import DatabaseBackedSheetsClient, GSpreadSheetsClient
from app.integrations.telegram import HttpTelegramClient, MockTelegramClient
from app.services.gemini_agent import (
    BUSINESS_MODE_FILE,
    get_effective_launch_mode,
)
from app.services.llm_factory import (
    build_comment_generator,
    build_content_generator,
    build_fallback_client,
    build_image_service,
    build_messenger_backend,
)
from app.services.meta_client import HttpMetaGraphClient, MockMetaGraphClient
from app.services.notification_service import NotificationService
from app.services.sheets_sync import ProductCatalogService
from app.services.telegram_owner_assistant import TelegramOwnerAssistant

logger = logging.getLogger(__name__)

JobHandler = Callable[[ScheduledJob], Awaitable[None]]


async def default_webhook_handler(job: ScheduledJob) -> None:
    """Default Phase 2 handler validating stored JSON payload for Phase 4+ routing."""
    payload = json.loads(job.payload_json)
    logger.info(
        "Processed queued webhook job key=%s object=%s",
        job.job_key,
        payload.get("object") if isinstance(payload, dict) else None,
    )


async def route_webhook_job(
    job: ScheduledJob,
    *,
    messenger_bot: Any = None,
    comment_automation: Any = None,
    meta_client: Any = None,
    notification_service: Any = None,
) -> None:
    """Route persisted Meta webhook payloads to Messenger AI or Comment-to-DM handlers."""
    payload = json.loads(job.payload_json)
    if not isinstance(payload, dict):
        return

    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue

        for item in entry.get("messaging") or []:
            if not isinstance(item, dict) or messenger_bot is None:
                continue
            sender = item.get("sender") or {}
            message = item.get("message") or {}
            psid = sender.get("id")
            text = message.get("text")
            if message.get("is_echo") or not psid or not text:
                continue

            turn = await messenger_bot.handle_message(
                psid=str(psid),
                message_text=str(text),
                external_message_id=message.get("mid"),
            )
            if meta_client is not None:
                from datetime import UTC, datetime

                await meta_client.send_messenger_message(
                    psid=str(psid),
                    text=turn.reply_text,
                    last_user_msg_at=datetime.now(UTC),
                )
            if turn.requires_human_handoff and notification_service is not None:
                await notification_service.notify_human_handoff(
                    psid=str(psid),
                    reason=turn.handoff_reason or "Customer requested support.",
                )
            if turn.confirmed_order_ids and notification_service is not None:
                active_mode = getattr(messenger_bot, "_launch_mode", "prelaunch")
                mode_file = getattr(messenger_bot, "_mode_file", None)
                effective_mode = get_effective_launch_mode(active_mode, state_file=mode_file)
                for oid in turn.confirmed_order_ids:
                    await notification_service.notify_order_by_id(
                        order_id=oid,
                        launch_mode=effective_mode,
                    )

        for change in entry.get("changes") or []:
            if not isinstance(change, dict) or comment_automation is None:
                continue
            if change.get("field") == "feed" and isinstance(change.get("value"), dict):
                await comment_automation.handle_feed_change(change["value"])


async def enqueue_webhook_event(
    event_id: str,
    *,
    arq_pool: ArqRedis | None,
) -> bool:
    """Enqueue an already-persisted event_id into ARQ if Redis pool is active."""
    if arq_pool is None:
        return False
    await arq_pool.enqueue_job("process_webhook_event", event_id, _job_id=event_id)
    return True


async def process_webhook_event(
    ctx: dict[str, Any],
    event_id: str,
    *,
    handler: JobHandler | None = None,
) -> str:
    """Execute a persisted webhook event job with automatic retry and audit logging."""
    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    retry_delay: int = ctx.get("retry_delay_seconds", 10)
    active_handler = handler or default_webhook_handler

    async with session_factory() as session:
        repo = AutomationRepository(session)
        existing = await repo.get_job_by_key(event_id)
        if existing is None or existing.status == JobStatus.COMPLETED:
            return "skipped"

        job = await repo.mark_job_processing(event_id)
        if job is None:
            return "skipped"

        try:
            await active_handler(job)
        except Exception as exc:
            next_status = await repo.mark_job_retry_or_failed(
                event_id,
                str(exc),
                retry_delay_seconds=retry_delay,
            )
            if next_status == JobStatus.RETRYING:
                attempt_num = ctx.get("job_try", job.attempts)
                defer_seconds = retry_delay * (2 ** max(attempt_num - 1, 0))
                logger.warning(
                    "Job %s failed (attempt %d/%d), scheduling retry in %ds: %s",
                    event_id,
                    job.attempts,
                    job.max_attempts,
                    defer_seconds,
                    exc,
                )
                if "job_try" in ctx:
                    raise Retry(defer=defer_seconds) from exc
                return "retrying"
            logger.error("Job %s permanently failed: %s", event_id, exc)
            return "failed"

        await repo.mark_job_completed(event_id)
        return "completed"


async def process_pending_jobs(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    retry_delay_seconds: int = 10,
    limit: int = 50,
    handler: JobHandler | None = None,
) -> dict[str, int]:
    """Fallback local runner that drains pending/retryable jobs directly from SQLite/DB."""
    async with session_factory() as session:
        repo = AutomationRepository(session)
        jobs = await repo.list_pending_or_retryable_jobs(limit=limit)

    summary = {"completed": 0, "retrying": 0, "failed": 0, "skipped": 0}
    ctx: dict[str, Any] = {
        "session_factory": session_factory,
        "retry_delay_seconds": retry_delay_seconds,
    }
    for job in jobs:
        outcome = await process_webhook_event(ctx, job.job_key, handler=handler)
        summary[outcome] = summary.get(outcome, 0) + 1
    return summary


async def worker_startup(ctx: dict[str, Any]) -> None:
    """Initialize DB engine and session factory for ARQ worker."""
    settings: Settings = ctx.get("settings") or get_settings()
    engine: AsyncEngine = create_async_engine_from_url(settings.database_url)
    ctx["engine"] = engine
    ctx["session_factory"] = create_session_factory(engine)
    ctx["retry_delay_seconds"] = settings.arq_retry_delay_seconds


async def worker_shutdown(ctx: dict[str, Any]) -> None:
    """Dispose DB engine cleanly on ARQ worker shutdown."""
    engine: AsyncEngine | None = ctx.get("engine")
    if engine is not None:
        await engine.dispose()


class WorkerSettings:
    """ARQ WorkerSettings entrypoint (`arq app.workers.event_worker.WorkerSettings`)."""

    _settings = get_settings()
    functions = [process_webhook_event]
    on_startup = worker_startup
    on_shutdown = worker_shutdown
    redis_settings = RedisSettings.from_dsn(_settings.redis_url)
    max_tries = _settings.arq_max_tries
    retry_jobs = True


def build_live_job_handler(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> JobHandler:
    """Assemble live Messenger, Comment-to-DM, Gemini, Sheets, and Telegram handlers."""
    sheets_client: Any = (
        GSpreadSheetsClient(
            service_account_file=settings.google_service_account_file,
            spreadsheet_name=settings.google_sheets_spreadsheet_name,
            spreadsheet_id=settings.google_sheets_spreadsheet_id,
        )
        if settings.google_service_account_file
        else DatabaseBackedSheetsClient(session_factory)
    )
    catalog = ProductCatalogService(
        sheets_client=sheets_client,
        session_factory=session_factory,
        cache_ttl_seconds=settings.price_cache_ttl_seconds,
    )
    fallback_client = build_fallback_client(settings)
    backend: Any = build_messenger_backend(settings, fallback_client=fallback_client)
    meta_client: Any = (
        HttpMetaGraphClient(
            page_id=settings.meta_page_id,
            page_access_token=settings.meta_page_access_token,
            api_version=settings.meta_graph_api_version,
        )
        if settings.meta_page_access_token
        else MockMetaGraphClient()
    )
    tg_client: Any = (
        HttpTelegramClient(
            bot_token=settings.telegram_bot_token,
            chat_id=settings.telegram_owner_chat_id,
        )
        if settings.telegram_bot_token and settings.telegram_owner_chat_id
        else MockTelegramClient()
    )
    notifier = NotificationService(telegram_client=tg_client, session_factory=session_factory)
    messenger_bot = MessengerBotService(
        session_factory=session_factory,
        catalog_service=catalog,
        backend=backend,
        launch_mode=settings.business_launch_mode,
        mode_file=BUSINESS_MODE_FILE,
    )
    comment_gen = build_comment_generator(settings, fallback_client=fallback_client)
    comment_auto = CommentToDMAutomation(
        page_id=settings.meta_page_id,
        meta_client=meta_client,
        session_factory=session_factory,
        reply_generator=comment_gen,
        catalog_service=catalog,
        launch_mode=settings.business_launch_mode,
        mode_file=BUSINESS_MODE_FILE,
    )

    async def _handler(job: ScheduledJob) -> None:
        await route_webhook_job(
            job,
            messenger_bot=messenger_bot,
            comment_automation=comment_auto,
            meta_client=meta_client,
            notification_service=notifier,
        )

    return _handler


async def _poll_telegram_commands_once(
    tg_client: HttpTelegramClient,
    notifier: NotificationService,
    settings: Settings,
    offset: int | None,
    auto_post: AutoPostAutomation | None = None,
) -> int | None:
    """Poll Telegram owner messages once and execute authorized owner commands."""
    updates = await tg_client.get_updates(offset=offset, timeout=0)
    next_offset = offset
    for upd in updates:
        upd_id = upd.get("update_id")
        if isinstance(upd_id, int):
            next_offset = upd_id + 1
        msg = upd.get("message") or {}
        chat = msg.get("chat") or {}
        text = msg.get("text")
        is_owner = str(chat.get("id", "")) == str(settings.telegram_owner_chat_id)
        if is_owner and isinstance(text, str):
            await notifier.handle_telegram_command(
                text=text,
                default_launch_mode=settings.business_launch_mode,
                mode_file=BUSINESS_MODE_FILE,
                auto_post=auto_post,
            )
    return next_offset


async def poll_recent_page_comments(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    meta_client: Any,
    comment_automation: CommentToDMAutomation,
    max_age_minutes: int = 120,
    now: datetime | None = None,
) -> int:
    """Fallback poller catching recent Page comments not pushed by Meta feed webhooks."""
    current_time = now or datetime.now(UTC)
    cutoff_epoch = int((current_time - timedelta(minutes=max_age_minutes)).timestamp())
    comments = await meta_client.fetch_recent_comments(post_limit=5, comment_limit=10)
    handled_count = 0

    for change in comments:
        cid = str(change.get("comment_id", "")).strip()
        created_epoch = change.get("created_time")
        if not cid:
            continue
        if isinstance(created_epoch, (int, float)) and created_epoch < cutoff_epoch:
            continue

        event_id = f"comment:{cid}:add"
        async with session_factory() as session:
            repo = AutomationRepository(session)
            is_new = await repo.record_event_and_enqueue_job(
                event_id=event_id,
                payload_json=json.dumps({"source": "comment_poller", "value": change}),
                object_type="page",
            )
            if not is_new:
                continue
            await repo.mark_job_processing(event_id)

        try:
            result = await comment_automation.handle_feed_change(change)
            async with session_factory() as session:
                repo = AutomationRepository(session)
                await repo.mark_job_completed(event_id)
            if result.get("handled"):
                handled_count += 1
        except Exception as exc:
            logger.warning("Comment poller error for %s: %s", cid, exc)
            async with session_factory() as session:
                repo = AutomationRepository(session)
                await repo.mark_job_retry_or_failed(event_id, str(exc), retry_delay_seconds=30)

    return handled_count


async def run_sqlite_worker_loop(poll_interval_seconds: float = 1.0) -> None:
    """Run local DB-backed background worker loop (`python -m app.workers.event_worker`)."""
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    engine = create_async_engine_from_url(settings.database_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)
    handler = build_live_job_handler(settings, session_factory)
    fallback_client = build_fallback_client(settings)
    owner_assistant = TelegramOwnerAssistant(
        api_key=settings.gemini_api_key,
        model=settings.gemini_classifier_model,
        fallback_client=fallback_client,
    )
    tg_client: HttpTelegramClient | None = (
        HttpTelegramClient(
            bot_token=settings.telegram_bot_token,
            chat_id=settings.telegram_owner_chat_id,
        )
        if settings.telegram_bot_token and settings.telegram_owner_chat_id
        else None
    )
    tg_notifier = (
        NotificationService(
            telegram_client=tg_client,
            session_factory=session_factory,
            owner_assistant=owner_assistant,
        )
        if tg_client is not None
        else None
    )
    meta_client: Any = (
        HttpMetaGraphClient(
            page_id=settings.meta_page_id,
            page_access_token=settings.meta_page_access_token,
            api_version=settings.meta_graph_api_version,
        )
        if settings.meta_page_access_token
        else MockMetaGraphClient()
    )
    catalog = ProductCatalogService(
        sheets_client=(
            GSpreadSheetsClient(
                service_account_file=settings.google_service_account_file,
                spreadsheet_name=settings.google_sheets_spreadsheet_name,
                spreadsheet_id=settings.google_sheets_spreadsheet_id,
            )
            if settings.google_service_account_file
            else DatabaseBackedSheetsClient(session_factory)
        ),
        session_factory=session_factory,
        cache_ttl_seconds=settings.price_cache_ttl_seconds,
    )
    comment_gen = build_comment_generator(settings, fallback_client=fallback_client)
    comment_auto = CommentToDMAutomation(
        page_id=settings.meta_page_id,
        meta_client=meta_client,
        session_factory=session_factory,
        reply_generator=comment_gen,
        catalog_service=catalog,
        launch_mode=settings.business_launch_mode,
        mode_file=BUSINESS_MODE_FILE,
    )
    content_gen = build_content_generator(settings, fallback_client=fallback_client)
    img_svc = build_image_service(settings, fallback_client=fallback_client)
    library_dir = Path(__file__).resolve().parent.parent.parent / "media" / "library"
    auto_post = AutoPostAutomation(
        session_factory=session_factory,
        meta_client=meta_client,
        notification_service=tg_notifier,
        content_generator=content_gen,
        image_service=img_svc,
        media_library_dir=library_dir,
        prefer_ai_images=True,
    )
    tg_offset: int | None = None
    loop_tick = 0
    logger.info("Live webhook worker loop started (page_id=%s).", settings.meta_page_id)
    try:
        while True:
            await process_pending_jobs(
                session_factory,
                retry_delay_seconds=settings.arq_retry_delay_seconds,
                handler=handler,
            )
            if loop_tick == 0 or loop_tick % 10 == 0:
                try:
                    await poll_recent_page_comments(
                        session_factory=session_factory,
                        meta_client=meta_client,
                        comment_automation=comment_auto,
                    )
                except Exception as exc:
                    logger.warning("Comment polling error: %s", exc)
            loop_tick += 1
            if tg_client is not None and tg_notifier is not None and loop_tick % 2 == 0:
                try:
                    tg_offset = await _poll_telegram_commands_once(
                        tg_client, tg_notifier, settings, tg_offset, auto_post=auto_post
                    )
                except Exception as exc:
                    logger.warning("Telegram command polling error: %s", exc)
            await asyncio.sleep(poll_interval_seconds)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run_sqlite_worker_loop())
