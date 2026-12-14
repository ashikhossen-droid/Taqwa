"""Phase 5 tests for order lifecycle, price snapshot immutability, and Sheets sync."""

from pathlib import Path

import pytest
from sqlalchemy import select

from app.automation.order_automation import OrderAutomationWorkflow
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base, Inventory, Order, OrderItem, OrderStatus
from app.integrations.google_sheets import InMemorySheetsClient
from app.schemas.customer import CustomerDetailsInput
from app.schemas.order import OrderItemInput
from app.services.customer_service import CustomerService
from app.services.order_service import (
    DuplicateOrderError,
    OrderService,
    OrderValidationError,
)
from app.services.sheets_sync import ProductCatalogService


def _sheet_rows() -> list[dict[str, object]]:
    return [
        {
            "SKU": "OIL-2L",
            "Product Name": "Ghani Mustard Oil",
            "Category": "Retail",
            "Pack Size": "2 Liter",
            "Price": 470,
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
async def test_order_lifecycle_price_snapshot_and_duplicate_prevention(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/orders.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    sheets = InMemorySheetsClient(initial_catalog=_sheet_rows())
    catalog = ProductCatalogService(sheets_client=sheets, session_factory=session_factory)
    await catalog.refresh_catalog()

    async with session_factory() as session:
        session.add(Inventory(product_sku="OIL-2L", quantity_on_hand=10, reserved_quantity=0))
        session.add(Inventory(product_sku="TUR-250", quantity_on_hand=10, reserved_quantity=0))
        await session.commit()

    customer_service = CustomerService(session_factory)
    order_service = OrderService(
        session_factory=session_factory,
        catalog_service=catalog,
        sheets_client=sheets,
    )
    workflow = OrderAutomationWorkflow(
        customer_service=customer_service,
        order_service=order_service,
    )

    details = CustomerDetailsInput(
        customer_name="মোস্তফা কামাল",
        phone="০১৭৬৪-৭৬৪১২৯",
        district="Pabna",
        upazila="Ishwardi",
        full_address="ঈশ্বরদী বাজার, পাবনা",
    )
    items = [
        OrderItemInput(sku="OIL-2L", quantity=2),  # 470 * 2 = 940
        OrderItemInput(sku="TUR-250", quantity=1),  # 120 * 1 = 120
    ]

    # Explicit customer approval is mandatory
    with pytest.raises(OrderValidationError):
        await workflow.process_checkout(
            psid="psid-order-100",
            customer_details=details,
            items=items,
            customer_approval=False,
            source_event_id="evt-order-1",
        )

    summary = await workflow.process_checkout(
        psid="psid-order-100",
        customer_details=details,
        items=items,
        customer_approval=True,
        whatsapp_opt_in=True,
        source_event_id="evt-order-2",
    )
    order = summary.order
    assert order.subtotal_bdt == 1060
    assert order.delivery_charge == 60
    assert order.total_bdt == 1120
    assert order.order_status == OrderStatus.CONFIRMED
    assert len(sheets.sheets["Orders"]) == 1

    # Duplicate source_event_id cannot create a duplicate order
    with pytest.raises(DuplicateOrderError):
        await workflow.process_checkout(
            psid="psid-order-100",
            customer_details=details,
            items=items,
            customer_approval=True,
            source_event_id="evt-order-2",
        )

    # Price update in catalog MUST NOT alter the confirmed order snapshot
    sheets.sheets["Price_Catalog"][0]["Price"] = 520
    await catalog.refresh_catalog(force=True)

    async with session_factory() as session:
        saved_order = (
            await session.execute(select(Order).where(Order.order_id == order.order_id))
        ).scalar_one()
        saved_items = (
            await session.execute(select(OrderItem).where(OrderItem.order_id == order.order_id))
        ).scalars().all()
        assert saved_order.total_bdt == 1120
        assert {i.product_sku: i.unit_price for i in saved_items} == {
            "OIL-2L": 470,
            "TUR-250": 120,
        }

    # Cancel releases reserved stock back to 10
    cancelled = await order_service.cancel_order(order_id=order.order_id, reason="Test cancel")
    assert cancelled.order_status == OrderStatus.CANCELLED
    async with session_factory() as session:
        inv = (
            await session.execute(select(Inventory).where(Inventory.product_sku == "OIL-2L"))
        ).scalar_one()
        assert inv.reserved_quantity == 0

    await engine.dispose()
