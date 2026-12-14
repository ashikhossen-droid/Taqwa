"""Phase 6 tests for Meta Graph API, Comment-to-DM, Telegram alerts, and Courier service."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.automation.comment_to_dm import CommentToDMAutomation
from app.automation.messenger_bot import MessengerBotService
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base, Customer, Order, OrderStatus
from app.db.repository import AutomationRepository
from app.integrations.courier import ManualCourierAdapter, SteadfastCourierAdapter
from app.integrations.google_sheets import InMemorySheetsClient
from app.integrations.telegram import HttpTelegramClient, MockTelegramClient
from app.services.delivery_service import DeliveryService, DeliveryValidationError
from app.services.gemini_agent import RuleBasedMockGeminiBackend
from app.services.meta_client import HttpMetaGraphClient, MetaAPIError, MockMetaGraphClient
from app.services.notification_service import NotificationService
from app.services.sheets_sync import ProductCatalogService
from app.workers.event_worker import process_pending_jobs, route_webhook_job


@pytest.mark.asyncio
async def test_meta_client_enforces_24h_window_and_private_reply_limits(tmp_path: Path) -> None:
    meta = MockMetaGraphClient()
    now = datetime.now(UTC)

    # 24h window enforced on Messenger Send API
    with pytest.raises(MetaAPIError):
        await meta.send_messenger_message(
            psid="psid-1",
            text="Hi",
            last_user_msg_at=now - timedelta(hours=25),
        )

    res = await meta.send_messenger_message(psid="psid-1", text="হ্যালো!", last_user_msg_at=now)
    assert res["recipient_id"] == "psid-1"

    # Private reply allowed once within 7 days, rejected if >7 days or repeated
    await meta.send_private_reply(comment_id="c_1", text="ইনবক্স দেখুন", comment_created_at=now)
    with pytest.raises(MetaAPIError):
        await meta.send_private_reply(comment_id="c_1", text="Duplicate", comment_created_at=now)
    with pytest.raises(MetaAPIError):
        await meta.send_private_reply(
            comment_id="c_old",
            text="Too old",
            comment_created_at=now - timedelta(days=8),
        )

    # HttpMetaGraphClient never leaks token in error message
    def fail_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=400, json={"error": {"message": "Bad token"}})

    http_meta = HttpMetaGraphClient(
        page_id="248750388325614",
        page_access_token="SECRET_META_TOKEN_XYZ",
        transport=httpx.MockTransport(fail_transport),
        max_retries=1,
    )
    with pytest.raises(MetaAPIError) as exc_info:
        await http_meta.reply_to_comment(comment_id="c_1", text="Test")
    assert "SECRET_META_TOKEN_XYZ" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_comment_to_dm_and_end_to_end_worker_routing(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/routing.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    meta = MockMetaGraphClient()
    telegram = MockTelegramClient()
    notifier = NotificationService(telegram_client=telegram, session_factory=session_factory)
    sheets = InMemorySheetsClient(
        initial_catalog=[
            {
                "SKU": "OIL-1L",
                "Product Name": "Ghani Mustard Oil",
                "Category": "Retail",
                "Pack Size": "1 Liter",
                "Price": 240,
                "Stock Status": "Available",
            },
            {
                "SKU": "OIL-WHL",
                "Product Name": "Ghani Mustard Oil",
                "Category": "Wholesale",
                "Pack Size": "30-180 Liter",
                "Price": "Quotation",
                "Stock Status": "Available",
            },
        ]
    )
    catalog = ProductCatalogService(sheets_client=sheets, session_factory=session_factory)
    messenger_bot = MessengerBotService(
        session_factory=session_factory,
        catalog_service=catalog,
        backend=RuleBasedMockGeminiBackend(),
    )
    comment_auto = CommentToDMAutomation(
        page_id="248750388325614",
        meta_client=meta,
        session_factory=session_factory,
    )

    # Self-comment by page must be ignored
    self_res = await comment_auto.handle_feed_change(
        {
            "item": "comment",
            "verb": "add",
            "comment_id": "c_self",
            "from": {"id": "248750388325614"},
            "message": "দাম কত?",
        }
    )
    assert self_res == {"handled": False, "reason": "self_comment_ignored"}

    # General non-keyword customer comment also receives a polite reply + Private Reply
    gen_res = await comment_auto.handle_feed_change(
        {
            "item": "comment",
            "verb": "add",
            "comment_id": "c_gen",
            "from": {"id": "cust-77", "name": "Rahim"},
            "message": "মাশাআল্লাহ অনেক ভালো",
        }
    )
    assert gen_res == {"handled": True, "comment_id": "c_gen", "public_replied": True}

    # Persist both a comment webhook event and a wholesale Messenger webhook event
    async with session_factory() as session:
        repo = AutomationRepository(session)
        await repo.record_event_and_enqueue_job(
            event_id="comment:c_100:add",
            payload_json=json.dumps(
                {
                    "object": "page",
                    "entry": [
                        {
                            "id": "248750388325614",
                            "changes": [
                                {
                                    "field": "feed",
                                    "value": {
                                        "item": "comment",
                                        "verb": "add",
                                        "comment_id": "c_100",
                                        "from": {"id": "cust-55", "name": "Karim"},
                                        "message": "১ লিটার সরিষার তেলের দাম কত?",
                                    },
                                }
                            ],
                        }
                    ],
                }
            ),
        )
        await repo.record_event_and_enqueue_job(
            event_id="msg:m_200",
            payload_json=json.dumps(
                {
                    "object": "page",
                    "entry": [
                        {
                            "id": "248750388325614",
                            "messaging": [
                                {
                                    "sender": {"id": "psid-whl-1"},
                                    "message": {"mid": "m_200", "text": "পাইকারি ৫০ লিটার তেল লাগবে"},
                                }
                            ],
                        }
                    ],
                }
            ),
        )

    summary = await process_pending_jobs(
        session_factory,
        handler=lambda job: route_webhook_job(
            job,
            messenger_bot=messenger_bot,
            comment_automation=comment_auto,
            meta_client=meta,
            notification_service=notifier,
        ),
    )
    assert summary["completed"] == 2
    assert len(meta.comment_replies) == 2
    assert len(meta.private_replies) == 2
    assert len(meta.sent_messages) == 1
    assert len(telegram.messages) == 1
    assert "HUMAN_HANDOFF" in telegram.messages[0]

    await engine.dispose()


@pytest.mark.asyncio
async def test_telegram_and_courier_approval_workflow(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/courier.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    # Telegram HTTP client formats URL correctly and hides bot token on failure
    captured_urls: list[str] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        return httpx.Response(status_code=200, json={"ok": True})

    tg_client = HttpTelegramClient(
        bot_token="12345:SECRET_BOT_TOKEN",
        chat_id="99999",
        transport=httpx.MockTransport(tg_handler),
    )
    await tg_client.send_message("Test alert")
    assert captured_urls == ["https://api.telegram.org/bot12345:SECRET_BOT_TOKEN/sendMessage"]

    # Seed confirmed order for courier shipment test
    async with session_factory() as session:
        cust = Customer(psid="psid-ship-1", name="আতিক")
        session.add(cust)
        await session.flush()
        session.add(
            Order(
                order_id="TMB-SHIP01",
                customer_id=cust.id,
                customer_name="আতিক",
                phone="01764764129",
                district="Pabna",
                upazila="Ishwardi",
                full_address="Ishwardi Bazar",
                subtotal_bdt=470,
                delivery_charge=60,
                discount_bdt=0,
                total_bdt=530,
                order_status=OrderStatus.CONFIRMED,
                customer_confirmation=True,
            )
        )
        await session.commit()

    delivery_service = DeliveryService(
        session_factory=session_factory,
        courier_adapter=ManualCourierAdapter(),
    )
    draft = await delivery_service.create_shipment_draft(order_id="TMB-SHIP01")
    assert draft.delivery_status == "DRAFT"

    # Unapproved dispatch must be blocked
    with pytest.raises(DeliveryValidationError):
        await delivery_service.dispatch_shipment(order_id="TMB-SHIP01", owner_approved=False)

    booked = await delivery_service.dispatch_shipment(order_id="TMB-SHIP01", owner_approved=True)
    assert booked.tracking_id is not None
    assert booked.tracking_id.startswith("MAN-TMB-SHIP01-")

    delivered = await delivery_service.update_delivery_status(
        order_id="TMB-SHIP01", status="DELIVERED"
    )
    assert delivered.delivered_at is not None

    # Steadfast adapter mock HTTP check
    def sf_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=200,
            json={"status": 200, "consignment": {"tracking_code": "SF-987654"}},
        )

    sf = SteadfastCourierAdapter(
        api_key="sf-key",
        secret_key="sf-secret",
        transport=httpx.MockTransport(sf_handler),
    )
    from app.integrations.courier import ShipmentRequest

    sf_res = await sf.create_parcel(
        ShipmentRequest(
            order_id="TMB-SF1",
            recipient_name="Test",
            recipient_phone="01700000000",
            recipient_address="Dhaka",
            cod_amount_bdt=500,
        )
    )
    assert sf_res.tracking_id == "SF-987654"

    await engine.dispose()


@pytest.mark.asyncio
async def test_prelaunch_mode_order_telegram_alert_and_owner_commands(tmp_path: Path) -> None:
    from app.schemas.order import AgentTurnOutput
    from app.services.gemini_agent import (
        AgentToolkit,
        get_effective_launch_mode,
        load_system_instructions,
    )

    db_url = f"sqlite+aiosqlite:///{tmp_path}/alerts.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    mode_file = tmp_path / "business_mode.txt"
    assert get_effective_launch_mode("prelaunch", state_file=mode_file) == "prelaunch"
    assert "প্রি-অর্ডার" in load_system_instructions("prelaunch")

    sheets = InMemorySheetsClient(
        initial_catalog=[
            {
                "SKU": "OIL-1L",
                "Product Name": "Ghani Mustard Oil",
                "Category": "Retail",
                "Pack Size": "1 Liter",
                "Price": 240,
                "Stock Status": "Available",
            }
        ]
    )
    catalog = ProductCatalogService(sheets_client=sheets, session_factory=session_factory)
    async with session_factory() as session:
        repo = AutomationRepository(session)
        cust = await repo.get_or_create_customer(psid="psid-pre-1")
        cust_id = cust.id

    toolkit = AgentToolkit(
        catalog_service=catalog,
        session_factory=session_factory,
        customer_id=cust_id,
        launch_mode="prelaunch",
        mode_file=mode_file,
    )
    avail = await toolkit.execute("get_product_availability", {"sku": "OIL-1L"})
    assert avail["ok"] is True
    assert avail["ready_stock_now"] is False
    assert avail["pre_order_open"] is True

    draft = await toolkit.execute(
        "create_order_draft",
        {
            "customer_data": {
                "customer_name": "Md. Test",
                "phone": "01750664910",
                "district": "Pabna",
                "upazila": "Ishwardi",
                "full_address": "Station Road, Ishwardi",
            },
            "items": [{"sku": "OIL-1L", "quantity": 1}],
        },
    )
    assert draft["ok"] is True
    confirmed = await toolkit.execute(
        "confirm_order",
        {"order_id": draft["order_id"], "customer_approval": True},
    )
    assert confirmed["ok"] is True
    assert draft["order_id"] in toolkit.confirmed_order_ids

    class _ConfirmingBackend:
        async def generate_turn(
            self,
            *,
            user_message: str,
            history: list[dict[str, str]],
            previous_interaction_id: str | None,
            toolkit: AgentToolkit,
        ) -> tuple[AgentTurnOutput, str | None]:
            return (
                AgentTurnOutput(
                    reply_text="প্রি-অর্ডার কনফার্ম হয়েছে",
                    intent="order_collection",
                    confirmed_order_ids=[draft["order_id"]],
                    session_status="CONFIRMED",
                ),
                "int-1",
            )

    tg = MockTelegramClient()
    meta = MockMetaGraphClient()
    notifier = NotificationService(telegram_client=tg, session_factory=session_factory)
    bot = MessengerBotService(
        session_factory=session_factory,
        catalog_service=catalog,
        backend=_ConfirmingBackend(),
        launch_mode="prelaunch",
        mode_file=mode_file,
    )

    async with session_factory() as session:
        repo = AutomationRepository(session)
        await repo.record_event_and_enqueue_job(
            event_id="msg:m_alert_1",
            payload_json=json.dumps(
                {
                    "object": "page",
                    "entry": [
                        {
                            "id": "248750388325614",
                            "messaging": [
                                {
                                    "sender": {"id": "psid-pre-1"},
                                    "message": {"mid": "m_alert_1", "text": "yes"},
                                }
                            ],
                        }
                    ],
                }
            ),
        )

    summary = await process_pending_jobs(
        session_factory,
        handler=lambda job: route_webhook_job(
            job,
            messenger_bot=bot,
            meta_client=meta,
            notification_service=notifier,
        ),
    )
    assert summary["completed"] == 1
    assert len(tg.messages) == 1
    assert draft["order_id"] in tg.messages[0]
    assert "প্রি-অর্ডার" in tg.messages[0]
    assert "01750664910" in tg.messages[0]

    # Owner Telegram commands work and persist mode toggles cleanly
    status_reply = await notifier.handle_telegram_command(
        text="/status",
        default_launch_mode="prelaunch",
        mode_file=mode_file,
    )
    assert "প্রি-লঞ্চ" in status_reply
    orders_reply = await notifier.handle_telegram_command(
        text="/orders",
        default_launch_mode="prelaunch",
        mode_file=mode_file,
    )
    assert draft["order_id"] in orders_reply
    mode_reply = await notifier.handle_telegram_command(
        text="/mode live",
        default_launch_mode="prelaunch",
        mode_file=mode_file,
    )
    assert "live" in mode_reply
    assert get_effective_launch_mode("prelaunch", state_file=mode_file) == "live"

    # Comment fallback poller handles recent comments once and skips stale ones
    from app.workers.event_worker import poll_recent_page_comments

    now_epoch = int(datetime.now(UTC).timestamp())
    meta.mock_recent_comments = [  # type: ignore[attr-defined]
        {
            "item": "comment",
            "verb": "add",
            "comment_id": "c_poll_fresh",
            "from": {"id": "cust-88"},
            "message": "dam koto",
            "created_time": now_epoch - 60,
        },
        {
            "item": "comment",
            "verb": "add",
            "comment_id": "c_poll_old",
            "from": {"id": "cust-89"},
            "message": "old comment",
            "created_time": now_epoch - 36000,
        },
    ]
    comment_auto = CommentToDMAutomation(
        page_id="248750388325614",
        meta_client=meta,
        session_factory=session_factory,
    )
    handled = await poll_recent_page_comments(
        session_factory=session_factory,
        meta_client=meta,
        comment_automation=comment_auto,
        max_age_minutes=120,
    )
    assert handled == 1
    assert any(r["comment_id"] == "c_poll_fresh" for r in meta.private_replies)
    # Second poll does not duplicate
    handled_again = await poll_recent_page_comments(
        session_factory=session_factory,
        meta_client=meta,
        comment_automation=comment_auto,
        max_age_minutes=120,
    )
    assert handled_again == 0

    # AI context-aware comment generator answers exact question in comment
    class _FakeCommentReplyGen:
        async def generate_replies(
            self,
            *,
            comment_text: str,
            catalog_summary: str,
            launch_mode: str,
        ) -> tuple[str, str]:
            assert "১ লিটার" in comment_text
            assert "OIL-1L" in catalog_summary
            return ("১ লিটার তেলের সম্ভাব্য দাম ২৪০ টাকা (আসন্ন লঞ্চ)।", "ইনবক্সে প্রি-অর্ডার করা যাবে।")

    ai_comment_auto = CommentToDMAutomation(
        page_id="248750388325614",
        meta_client=meta,
        session_factory=session_factory,
        reply_generator=_FakeCommentReplyGen(),
        catalog_service=catalog,
        launch_mode="prelaunch",
        mode_file=mode_file,
    )
    await ai_comment_auto.handle_feed_change(
        {
            "item": "comment",
            "verb": "add",
            "comment_id": "c_ai_1",
            "from": {"id": "cust-99"},
            "message": "১ লিটার সরিষার তেল কত?",
        }
    )
    assert meta.comment_replies[-1]["text"].startswith("১ লিটার তেলের সম্ভাব্য দাম ২৪০ টাকা")

    # Telegram /approvepost and /unapprovepost toggle indefinite 7 AM/7 PM auto-publishing
    from app.automation.auto_post import (
        AUTO_PUBLISH_FILE,
        get_auto_publish_enabled,
        set_auto_publish_enabled,
    )

    prev_state = get_auto_publish_enabled(default=True, state_file=AUTO_PUBLISH_FILE)
    try:
        un_rep = await notifier.handle_telegram_command(
            text="/unapprovepost",
            default_launch_mode="prelaunch",
            mode_file=mode_file,
        )
        assert "/unapprovepost" in un_rep
        assert get_auto_publish_enabled(default=True, state_file=AUTO_PUBLISH_FILE) is False

        ap_rep = await notifier.handle_telegram_command(
            text="/approvepost",
            default_launch_mode="prelaunch",
            mode_file=mode_file,
        )
        assert "সকাল ৭:০০" in ap_rep
        assert get_auto_publish_enabled(default=True, state_file=AUTO_PUBLISH_FILE) is True
    finally:
        set_auto_publish_enabled(prev_state, state_file=AUTO_PUBLISH_FILE)

    await engine.dispose()
