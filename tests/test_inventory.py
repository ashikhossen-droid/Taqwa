"""Phase 5 tests for inventory reservation, release, shipment deduction, and concurrency."""

import asyncio
from pathlib import Path

import pytest

from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base, Inventory, Product
from app.services.inventory_service import InsufficientStockError, InventoryService


@pytest.mark.asyncio
async def test_inventory_prevents_concurrent_overselling_and_releases_on_cancel(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/inv.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    async with session_factory() as session:
        session.add(
            Product(
                sku="OIL-1L",
                name="Ghani Mustard Oil",
                category="Retail",
                pack_size="1 Liter",
                price_bdt=240,
            )
        )
        await session.flush()
        session.add(
            Inventory(
                product_sku="OIL-1L",
                quantity_on_hand=3,
                reserved_quantity=0,
                low_stock_threshold=2,
            )
        )
        await session.commit()

    inv_service = InventoryService()

    async def try_reserve(order_id: str) -> bool:
        async with session_factory() as session:
            try:
                await inv_service.reserve_stock(
                    session, sku="OIL-1L", quantity=2, order_id=order_id
                )
                await session.commit()
                return True
            except InsufficientStockError:
                await session.rollback()
                return False

    results = await asyncio.gather(try_reserve("ORD-1"), try_reserve("ORD-2"))
    # Only one 2-unit reservation can succeed out of 3 units in stock
    assert sorted(results) == [False, True]

    async with session_factory() as session:
        assert await inv_service.get_available_quantity(session, "OIL-1L") == 1
        low = await inv_service.list_low_stock(session)
        assert len(low) == 1
        await inv_service.release_stock(session, sku="OIL-1L", quantity=2, order_id="ORD-1")
        await session.commit()
        assert await inv_service.get_available_quantity(session, "OIL-1L") == 3

        # Reserve 2 and ship 2 -> quantity_on_hand drops from 3 to 1
        await inv_service.reserve_stock(session, sku="OIL-1L", quantity=2, order_id="ORD-3")
        await inv_service.deduct_on_shipment(session, sku="OIL-1L", quantity=2, order_id="ORD-3")
        await session.commit()
        assert await inv_service.get_available_quantity(session, "OIL-1L") == 1

    await engine.dispose()
