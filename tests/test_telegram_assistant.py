"""Tests for natural Bengali conversational Telegram assistant and dynamic schedule ticks."""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.automation.auto_post import AutoPostAutomation, get_auto_publish_enabled
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base
from app.integrations.telegram import MockTelegramClient
from app.services.image_service import MockImageService
from app.services.meta_client import MockMetaGraphClient
from app.services.notification_service import NotificationService
from app.services.owner_preferences import format_owner_instructions_block, get_owner_preferences
from app.services.telegram_owner_assistant import TelegramOwnerAssistant
from app.workers.scheduled_worker import run_dynamic_schedule_tick

DHAKA_TZ = ZoneInfo("Asia/Dhaka")


@pytest.mark.asyncio
async def test_natural_bengali_telegram_assistant_controls_and_chat(tmp_path: Path) -> None:
    engine = create_async_engine_from_url(f"sqlite+aiosqlite:///{tmp_path}/tg.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    tg = MockTelegramClient()
    meta = MockMetaGraphClient()
    prefs_file = tmp_path / "owner_preferences.json"
    mode_file = tmp_path / "business_mode.txt"
    autopub_file = tmp_path / "auto_publish.txt"

    notifier = NotificationService(
        telegram_client=tg,
        session_factory=session_factory,
        owner_assistant=TelegramOwnerAssistant(),
        prefs_file=prefs_file,
    )
    auto_post = AutoPostAutomation(
        session_factory=session_factory,
        meta_client=meta,
        notification_service=notifier,
        image_service=MockImageService(),
        media_dir=tmp_path / "media",
    )

    # 1. Compound natural Bengali instruction (short replies + 3x daily posts)
    reply1 = await notifier._owner_assistant.handle_message(
        text="এখন থেকে কমেন্টের রিপ্লাই ছোট করে দিবা আর প্রতিদিন তিনবেলা নতুন ছবি দিয়ে পোস্ট করো",
        session_factory=session_factory,
        telegram_client=tg,
        mode_file=mode_file,
        prefs_file=prefs_file,
        auto_publish_file=autopub_file,
        auto_post=auto_post,
    )
    prefs = get_owner_preferences(state_file=prefs_file)
    assert prefs["reply_length"] == "short"
    assert prefs["post_times"] == ["07:00", "13:00", "19:00"]
    assert get_auto_publish_enabled(default=False, state_file=autopub_file) is True
    assert "অজানা কমান্ড" not in reply1

    # 2. Custom behavioral rule persisted and formatted into AI prompt block
    await notifier.handle_telegram_command(
        text="এখন থেকে প্রতিটি কমেন্টে ক্রেতাদের ভাই বা আপু বলে সম্মান দিয়ে লিখবে",
        default_launch_mode="prelaunch",
        mode_file=mode_file,
        auto_post=auto_post,
    )
    block = format_owner_instructions_block(state_file=prefs_file)
    assert "সংক্ষিপ্ত রিপ্লাই" in block
    assert "ভাই বা আপু" in block

    # 3. Immediate publish via natural Bengali sentence
    pub_reply = await notifier.handle_telegram_command(
        text="এখনই সরিষার তেল নিয়ে একটা নতুন পোস্ট দাও",
        default_launch_mode="prelaunch",
        mode_file=mode_file,
        auto_post=auto_post,
    )
    assert "পাবলিশ হয়ে গেছে" in pub_reply
    assert len(meta.published_posts) == 1

    # 4. Natural Bengali pause command + casual chat fallback (never rejects as unknown command)
    pause_reply = await notifier._owner_assistant.handle_message(
        text="পোস্ট এখন দিও না, বন্ধ রাখো",
        session_factory=session_factory,
        telegram_client=tg,
        mode_file=mode_file,
        prefs_file=prefs_file,
        auto_publish_file=autopub_file,
        auto_post=auto_post,
    )
    assert "বন্ধ রাখা হয়েছে" in pause_reply
    assert get_auto_publish_enabled(default=True, state_file=autopub_file) is False

    chat_reply = await notifier.handle_telegram_command(
        text="আসসালামু আলাইকুম বন্ধু, কেমন আছো?",
        default_launch_mode="prelaunch",
        mode_file=mode_file,
        auto_post=auto_post,
    )
    assert "অজানা কমান্ড" not in chat_reply

    await engine.dispose()


@pytest.mark.asyncio
async def test_dynamic_schedule_tick_supports_three_daily_posts(tmp_path: Path) -> None:
    engine = create_async_engine_from_url(f"sqlite+aiosqlite:///{tmp_path}/sched3.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    tg = MockTelegramClient()
    meta = MockMetaGraphClient()
    prefs_file = tmp_path / "prefs.json"
    mode_file = tmp_path / "mode.txt"
    autopub_file = tmp_path / "autopub.txt"

    auto_post = AutoPostAutomation(
        session_factory=session_factory,
        meta_client=meta,
        notification_service=NotificationService(
            telegram_client=tg,
            session_factory=session_factory,
        ),
        image_service=MockImageService(),
        media_dir=tmp_path / "media",
    )

    from app.services.owner_preferences import update_owner_preferences

    update_owner_preferences(post_times=["07:00", "13:00", "19:00"], state_file=prefs_file)

    for hh, mm, expected_slot in [(7, 0, "morning"), (13, 0, "at_1300"), (19, 0, "evening")]:
        slots = await run_dynamic_schedule_tick(
            auto_post=auto_post,
            now=datetime(2026, 12, 19, hh, mm, tzinfo=DHAKA_TZ),
            mode_file=mode_file,
            prefs_file=prefs_file,
            auto_publish_file=autopub_file,
        )
        assert slots == [expected_slot]

    # Non-matching minute should do nothing
    idle_slots = await run_dynamic_schedule_tick(
        auto_post=auto_post,
        now=datetime(2026, 12, 19, 15, 30, tzinfo=DHAKA_TZ),
        mode_file=mode_file,
        prefs_file=prefs_file,
        auto_publish_file=autopub_file,
    )
    assert idle_slots == []
    assert len(meta.published_posts) == 3

    await engine.dispose()
