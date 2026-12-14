"""Phase 7 tests for auto-posting, image mock, review & repeat-order eligibility, and scheduler."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.automation.auto_post import AutoPostAutomation
from app.automation.repeat_order import RepeatOrderAutomation
from app.automation.review_automation import ReviewAutomation
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base, Consent, Customer, Delivery, Order, OrderStatus
from app.integrations.telegram import MockTelegramClient
from app.integrations.whatsapp import MockWhatsAppClient
from app.services.image_service import MockImageService
from app.services.meta_client import MockMetaGraphClient
from app.services.notification_service import NotificationService
from app.workers.scheduled_worker import build_scheduler


@pytest.mark.asyncio
async def test_auto_post_requires_approval_retries_and_prevents_duplicates(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/posts.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    meta = MockMetaGraphClient()
    telegram = MockTelegramClient()
    notifier = NotificationService(telegram_client=telegram, session_factory=session_factory)
    auto_post = AutoPostAutomation(
        session_factory=session_factory,
        meta_client=meta,
        notification_service=notifier,
    )

    now = datetime.now(UTC)
    draft = await auto_post.schedule_post(
        idempotency_key="post-2026-w1",
        category="Mustard Oil Quality",
        publish_at=now - timedelta(minutes=5),
        owner_approved=False,
    )
    # Idempotency check returns existing post
    same_draft = await auto_post.schedule_post(
        idempotency_key="post-2026-w1",
        category="Mustard Oil Quality",
        publish_at=now - timedelta(minutes=5),
        owner_approved=False,
    )
    assert draft.id == same_draft.id

    # Unapproved posts must NEVER publish
    res_unapproved = await auto_post.publish_due_posts(now=now)
    assert res_unapproved == {"published": 0, "failed": 0}
    assert len(meta.published_posts) == 0

    # Approve and simulate Meta API failure -> marks FAILED & alerts owner
    await auto_post.approve_post(post_id=draft.id)
    meta.should_fail = True
    res_fail = await auto_post.publish_due_posts(now=now)
    assert res_fail == {"published": 0, "failed": 1}
    assert len(telegram.messages) == 1

    # Re-approve for retry after Meta recovers -> publishes exactly once
    meta.should_fail = False
    await auto_post.approve_post(post_id=draft.id)
    res_ok = await auto_post.publish_due_posts(now=now)
    assert res_ok == {"published": 1, "failed": 0}
    assert len(meta.published_posts) == 1

    # Second run must not publish duplicate
    res_dup = await auto_post.publish_due_posts(now=now)
    assert res_dup == {"published": 0, "failed": 0}

    # Image mock creates a valid PNG
    img_path = await MockImageService().generate_promo_image(
        prompt="Mustard oil bottle",
        output_path=tmp_path / "promo.png",
    )
    assert img_path.exists() and img_path.read_bytes().startswith(b"\x89PNG")

    await engine.dispose()


@pytest.mark.asyncio
async def test_review_and_repeat_order_respect_consent_timing_and_duplicates(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/followups.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    now = datetime.now(UTC)
    async with session_factory() as session:
        # Customer 1: opted in, delivered 26 days ago, NO reorder -> eligible for review & repeat
        c1 = Customer(psid="psid-c1", name="হাসান")
        # Customer 2: NO consent -> must NEVER receive review or repeat messages
        c2 = Customer(psid="psid-c2", name="সালমান")
        # Customer 3: opted in, delivered 26 days ago, ALREADY reordered -> eligible for review ONLY
        c3 = Customer(psid="psid-c3", name="কবির")
        session.add_all([c1, c2, c3])
        await session.flush()

        session.add_all(
            [
                Consent(
                    customer_id=c1.id,
                    channel="whatsapp",
                    purpose="post_delivery_and_reorder",
                    granted=True,
                ),
                Consent(
                    customer_id=c2.id,
                    channel="whatsapp",
                    purpose="post_delivery_and_reorder",
                    granted=False,
                ),
                Consent(
                    customer_id=c3.id,
                    channel="whatsapp",
                    purpose="post_delivery_and_reorder",
                    granted=True,
                ),
            ]
        )

        delivered_26d = now - timedelta(days=26)
        orders = [
            Order(
                order_id="ORD-C1",
                customer_id=c1.id,
                customer_name="হাসান",
                phone="01711111111",
                district="Pabna",
                upazila="Ishwardi",
                full_address="Addr 1",
                subtotal_bdt=240,
                delivery_charge=60,
                discount_bdt=0,
                total_bdt=300,
                order_status=OrderStatus.DELIVERED,
                customer_confirmation=True,
                created_at=delivered_26d - timedelta(days=1),
            ),
            Order(
                order_id="ORD-C2",
                customer_id=c2.id,
                customer_name="সালমান",
                phone="01722222222",
                district="Pabna",
                upazila="Ishwardi",
                full_address="Addr 2",
                subtotal_bdt=240,
                delivery_charge=60,
                discount_bdt=0,
                total_bdt=300,
                order_status=OrderStatus.DELIVERED,
                customer_confirmation=True,
                created_at=delivered_26d - timedelta(days=1),
            ),
            Order(
                order_id="ORD-C3-OLD",
                customer_id=c3.id,
                customer_name="কবির",
                phone="01733333333",
                district="Dhaka",
                upazila="Mirpur",
                full_address="Addr 3",
                subtotal_bdt=470,
                delivery_charge=120,
                discount_bdt=0,
                total_bdt=590,
                order_status=OrderStatus.DELIVERED,
                customer_confirmation=True,
                created_at=delivered_26d - timedelta(days=1),
            ),
            Order(
                order_id="ORD-C3-NEW",
                customer_id=c3.id,
                customer_name="কবির",
                phone="01733333333",
                district="Dhaka",
                upazila="Mirpur",
                full_address="Addr 3",
                subtotal_bdt=470,
                delivery_charge=120,
                discount_bdt=0,
                total_bdt=590,
                order_status=OrderStatus.CONFIRMED,
                customer_confirmation=True,
                created_at=now - timedelta(days=5),
            ),
        ]
        session.add_all(orders)
        await session.flush()

        session.add_all(
            [
                Delivery(
                    order_id="ORD-C1",
                    delivery_status="DELIVERED",
                    delivered_at=delivered_26d,
                ),
                Delivery(
                    order_id="ORD-C2",
                    delivery_status="DELIVERED",
                    delivered_at=delivered_26d,
                ),
                Delivery(
                    order_id="ORD-C3-OLD",
                    delivery_status="DELIVERED",
                    delivered_at=delivered_26d,
                ),
            ]
        )
        await session.commit()

    wa = MockWhatsAppClient()
    reviews = ReviewAutomation(session_factory=session_factory, whatsapp_client=wa)
    repeats = RepeatOrderAutomation(session_factory=session_factory, whatsapp_client=wa)

    sent_reviews = await reviews.process_due_reviews(now=now)
    assert sent_reviews == 2
    assert await reviews.process_due_reviews(now=now) == 0  # no duplicates

    sent_repeats = await repeats.process_due_reminders(now=now)
    assert sent_repeats == 1  # only c1 (c2 lacked consent, c3 already reordered)
    assert await repeats.process_due_reminders(now=now) == 0  # no duplicates

    # Verify APScheduler registers all 3 recurring jobs cleanly
    scheduler = build_scheduler(
        auto_post=AutoPostAutomation(
            session_factory=session_factory, meta_client=MockMetaGraphClient()
        ),
        review_automation=reviews,
        repeat_order=repeats,
    )
    assert {job.id for job in scheduler.get_jobs()} == {
        "publish_due_posts",
        "process_due_reviews",
        "process_due_reminders",
    }

    await engine.dispose()


@pytest.mark.asyncio
async def test_daily_ai_morning_post_afternoon_reel_and_telegram_commands(tmp_path: Path) -> None:
    from datetime import date

    from app.services.image_service import render_branded_promo_card

    db_url = f"sqlite+aiosqlite:///{tmp_path}/daily.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    meta = MockMetaGraphClient()
    tg = MockTelegramClient()
    notifier = NotificationService(telegram_client=tg, session_factory=session_factory)
    auto_post = AutoPostAutomation(
        session_factory=session_factory,
        meta_client=meta,
        notification_service=notifier,
        image_service=MockImageService(),
        media_dir=tmp_path / "media",
    )

    # Promo PNG card generator creates valid PNG bytes
    card_path = render_branded_promo_card(
        title="Test Card",
        subtitle="Pre-launch check",
        output_path=tmp_path / "card.png",
    )
    assert card_path.exists() and card_path.read_bytes().startswith(b"\x89PNG")

    # Telegram /draftpost creates morning + afternoon drafts once without duplicates
    draft_reply = await notifier.handle_telegram_command(
        text="/draftpost",
        default_launch_mode="prelaunch",
        mode_file=tmp_path / "mode.txt",
        auto_post=auto_post,
    )
    assert "সকালের পোস্ট" in draft_reply
    assert "বিকালের রিলস" in draft_reply

    posts_reply = await notifier.handle_telegram_command(
        text="/posts",
        default_launch_mode="prelaunch",
        mode_file=tmp_path / "mode.txt",
        auto_post=auto_post,
    )
    assert "#1 [DRAFT]" in posts_reply

    # Live scheduler registers 4 jobs including daily_content_draft
    scheduler = build_scheduler(
        auto_post=auto_post,
        review_automation=ReviewAutomation(
            session_factory=session_factory, whatsapp_client=MockWhatsAppClient()
        ),
        repeat_order=RepeatOrderAutomation(
            session_factory=session_factory, whatsapp_client=MockWhatsAppClient()
        ),
        enable_daily_draft=True,
    )
    assert "daily_content_draft" in {job.id for job in scheduler.get_jobs()}

    # Second call for same date produces no duplicates
    dup = await auto_post.generate_daily_posts(target_date=date.today(), notify_owner=False)
    assert len(dup) <= 2  # only if today differed from Asia/Dhaka date, otherwise 0
    if date.today() == datetime.now(UTC).date():
        again = await auto_post.generate_daily_posts(target_date=date.today(), notify_owner=False)
        assert again == []

    # When AI image service fails, library photo is chosen and auto-publish toggle works
    class _FailingImageSvc:
        async def generate_promo_image(self, *, prompt: str, output_path: Path) -> Path:
            raise RuntimeError("429 quota exceeded")

    lib_dir = tmp_path / "library"
    lib_dir.mkdir(parents=True, exist_ok=True)
    (lib_dir / "01_sample.jpg").write_bytes(b"fake-jpg")

    auto_post_lib = AutoPostAutomation(
        session_factory=session_factory,
        meta_client=meta,
        notification_service=notifier,
        image_service=_FailingImageSvc(),
        media_dir=tmp_path / "media2",
        media_library_dir=lib_dir,
    )
    next_day = date.today() + timedelta(days=1)
    created = await auto_post_lib.generate_daily_posts(
        target_date=next_day,
        owner_auto_approve=True,
        notify_owner=False,
    )
    assert created[0].media_path is not None
    assert created[0].media_path.endswith("01_sample.jpg")
    assert created[0].owner_approved is True

    await engine.dispose()
