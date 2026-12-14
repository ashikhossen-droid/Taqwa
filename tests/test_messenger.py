"""Phase 4 tests for Bengali/English Gemini Messenger AI, tools, persistence, and handoff."""

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.automation.messenger_bot import MessengerBotService
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base, CustomerSession, SessionStatus
from app.integrations.google_sheets import InMemorySheetsClient
from app.services.gemini_agent import AgentToolkit, RuleBasedMockGeminiBackend
from app.services.sheets_sync import ProductCatalogService


def _catalog_rows() -> list[dict[str, object]]:
    return [
        {
            "SKU": "OIL-1L",
            "Product Name": "Ghani Mustard Oil",
            "Category": "Retail",
            "Pack Size": "1 Liter",
            "Price": 240,
            "Stock Status": "Available",
        },
        {
            "SKU": "OIL-2L",
            "Product Name": "Ghani Mustard Oil",
            "Category": "Retail",
            "Pack Size": "2 Liter",
            "Price": 470,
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
        {
            "SKU": "TUR-250",
            "Product Name": "Turmeric Powder",
            "Category": "Retail",
            "Pack Size": "250g",
            "Price": 120,
            "Stock Status": "Available",
        },
    ]


@pytest.mark.asyncio
async def test_bengali_english_retail_wholesale_and_restart_persistence(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/messenger.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    sheets = InMemorySheetsClient(initial_catalog=_catalog_rows())
    catalog = ProductCatalogService(sheets_client=sheets, session_factory=session_factory)
    bot = MessengerBotService(
        session_factory=session_factory,
        catalog_service=catalog,
        backend=RuleBasedMockGeminiBackend(),
    )

    # 1. Bengali retail query (uses live catalog tool, never hardcoded price)
    resp1 = await bot.handle_message(psid="psid-b1", message_text="২ লিটার সরিষার তেল দাম কত ঈশ্বরদী")
    assert "470" in resp1.reply_text
    assert "60" in resp1.reply_text
    assert resp1.intent == "retail_inquiry"
    assert "get_product_price" in resp1.tool_calls_executed
    assert "calculate_order_total" in resp1.tool_calls_executed

    # 2. Spelling variation (transliterated Bengali)
    resp2 = await bot.handle_message(psid="psid-b2", message_text="1L sorishar tel lagbe")
    assert "240" in resp2.reply_text

    # 3. Wholesale inquiry triggers quotation & handoff
    resp3 = await bot.handle_message(psid="psid-w1", message_text="পাইকারি ৫০ লিটার তেল লাগবে")
    assert resp3.intent == "wholesale_inquiry"
    assert resp3.requires_human_handoff is True

    # 4. Restart simulation: create a fresh MessengerBotService against the same DB
    await engine.dispose()
    engine2 = create_async_engine_from_url(db_url)
    session_factory2 = create_session_factory(engine2)
    async with session_factory2() as session:
        saved_sess = (
            await session.execute(
                select(CustomerSession).where(CustomerSession.psid == "psid-b1")
            )
        ).scalar_one()
        history = json.loads(saved_sess.history_json)
        assert len(history) == 2
        assert saved_sess.status == SessionStatus.COLLECTING_DETAILS

    # 5. Catalog outage must fail closed (never invent a price)
    sheets.should_fail = True
    catalog.invalidate_cache()
    bot2 = MessengerBotService(
        session_factory=session_factory2,
        catalog_service=catalog,
        backend=RuleBasedMockGeminiBackend(),
    )
    resp_err = await bot2.handle_message(psid="psid-b1", message_text="হলুদ গুঁড়া দাম কত?")
    assert "যাচাইকৃত বর্তমান দাম পাওয়া যাচ্ছে না" in resp_err.reply_text

    await engine2.dispose()


@pytest.mark.asyncio
async def test_toolkit_rejects_unapproved_confirmation_and_invalid_phone(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/tools.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    sheets = InMemorySheetsClient(initial_catalog=_catalog_rows())
    catalog = ProductCatalogService(sheets_client=sheets, session_factory=session_factory)
    toolkit = AgentToolkit(
        catalog_service=catalog,
        session_factory=session_factory,
        customer_id=1,
    )

    # Create dummy customer row to satisfy FK
    from app.db.repository import AutomationRepository

    async with session_factory() as session:
        repo = AutomationRepository(session)
        c = await repo.get_or_create_customer("psid-tool-1")
        toolkit._customer_id = c.id

    # Invalid phone must be rejected
    bad_draft = await toolkit.execute(
        "create_order_draft",
        {
            "customer_data": {
                "customer_name": "রহিম",
                "phone": "12345",
                "district": "Pabna",
                "upazila": "Ishwardi",
                "full_address": "Station Road",
            },
            "items": [{"sku": "OIL-1L", "quantity": 1}],
        },
    )
    assert bad_draft["ok"] is False

    # Valid draft with Bengali digits normalized
    good_draft = await toolkit.execute(
        "create_order_draft",
        {
            "customer_data": {
                "customer_name": "রহিম",
                "phone": "০১৭৬৪-৭৬৪১২৯",
                "district": "Pabna",
                "upazila": "Ishwardi",
                "full_address": "Station Road, Ishwardi",
            },
            "items": [{"sku": "OIL-1L", "quantity": 2}],
        },
    )
    assert good_draft["ok"] is True
    assert good_draft["total_bdt"] == 240 * 2 + 60

    # Confirmation without explicit customer_approval=True must fail
    unapproved = await toolkit.execute(
        "confirm_order",
        {"order_id": good_draft["order_id"], "customer_approval": False},
    )
    assert unapproved["ok"] is False

    approved = await toolkit.execute(
        "confirm_order",
        {"order_id": good_draft["order_id"], "customer_approval": True},
    )
    assert approved["ok"] is True
    assert approved["order_status"] == "CONFIRMED"

    await engine.dispose()
