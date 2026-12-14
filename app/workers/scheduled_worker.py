"""Single-instance APScheduler worker for auto-posts, reviews, and repeat reminders."""

import asyncio
import logging
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.automation.auto_post import (
    AUTO_PUBLISH_FILE,
    AutoPostAutomation,
    get_auto_publish_enabled,
)
from app.automation.repeat_order import RepeatOrderAutomation
from app.automation.review_automation import ReviewAutomation
from app.config import get_settings
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base
from app.integrations.telegram import HttpTelegramClient, MockTelegramClient
from app.integrations.whatsapp import MockWhatsAppClient
from app.services.gemini_agent import BUSINESS_MODE_FILE, get_effective_launch_mode
from app.services.llm_factory import build_content_generator, build_image_service
from app.services.meta_client import HttpMetaGraphClient, MockMetaGraphClient
from app.services.notification_service import NotificationService

logger = logging.getLogger(__name__)


def build_scheduler(
    *,
    auto_post: AutoPostAutomation,
    review_automation: ReviewAutomation,
    repeat_order: RepeatOrderAutomation,
    enable_daily_draft: bool = False,
    default_launch_mode: str = "prelaunch",
) -> AsyncIOScheduler:
    """Create and configure APScheduler jobs without starting the loop."""
    scheduler = AsyncIOScheduler(timezone="Asia/Dhaka")
    scheduler.add_job(
        auto_post.publish_due_posts,
        trigger="interval",
        minutes=5,
        id="publish_due_posts",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        review_automation.process_due_reviews,
        trigger="interval",
        hours=6,
        id="process_due_reviews",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        repeat_order.process_due_reminders,
        trigger="interval",
        hours=12,
        id="process_due_reminders",
        replace_existing=True,
        max_instances=1,
    )
    if enable_daily_draft:
        async def _run_daily_slot(slot: str) -> None:
            mode = get_effective_launch_mode(default_launch_mode, state_file=BUSINESS_MODE_FILE)
            auto_pub = get_auto_publish_enabled(default=True, state_file=AUTO_PUBLISH_FILE)
            if not auto_pub:
                # In manual mode, only generate drafts on the 7 AM slot for owner approval
                if slot == "morning":
                    await auto_post.generate_daily_posts(
                        launch_mode=mode,
                        include_reel=True,
                        owner_auto_approve=False,
                        notify_owner=True,
                        slot="morning",
                    )
                return

            await auto_post.generate_daily_posts(
                launch_mode=mode,
                include_reel=(slot == "morning"),
                owner_auto_approve=True,
                notify_owner=False,
                slot=slot,
            )
            await auto_post.publish_due_posts()

        async def _generate_morning() -> None:
            await _run_daily_slot("morning")

        async def _generate_evening() -> None:
            await _run_daily_slot("evening")

        scheduler.add_job(
            _generate_morning,
            trigger="cron",
            hour=7,
            minute=0,
            id="daily_content_draft",
            replace_existing=True,
            max_instances=1,
        )
        scheduler.add_job(
            _generate_evening,
            trigger="cron",
            hour=19,
            minute=0,
            id="daily_evening_post",
            replace_existing=True,
            max_instances=1,
        )
    return scheduler


async def run_scheduler_forever(scheduler: AsyncIOScheduler) -> None:
    """Start the single-instance scheduler and keep running until cancelled."""
    scheduler.start()
    logger.info("Scheduled worker started with %d jobs.", len(scheduler.get_jobs()))
    try:
        while True:
            await asyncio.sleep(60)
    finally:
        scheduler.shutdown(wait=False)


async def run_live_scheduler() -> None:
    """Live entrypoint (`python -m app.workers.scheduled_worker`) for daily posts & reviews."""
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    engine = create_async_engine_from_url(settings.database_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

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
    content_gen = build_content_generator(settings)
    img_svc = build_image_service(settings)
    library_dir = Path(__file__).resolve().parent.parent.parent / "media" / "library"
    auto_post = AutoPostAutomation(
        session_factory=session_factory,
        meta_client=meta_client,
        notification_service=notifier,
        content_generator=content_gen,
        image_service=img_svc,
        media_library_dir=library_dir,
        prefer_ai_images=True,
    )
    wa_client = MockWhatsAppClient()
    scheduler = build_scheduler(
        auto_post=auto_post,
        review_automation=ReviewAutomation(
            session_factory=session_factory, whatsapp_client=wa_client
        ),
        repeat_order=RepeatOrderAutomation(
            session_factory=session_factory, whatsapp_client=wa_client
        ),
        enable_daily_draft=True,
        default_launch_mode=settings.business_launch_mode,
    )
    try:
        await run_scheduler_forever(scheduler)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run_live_scheduler())
