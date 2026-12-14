"""Phase 3 tests for Google Sheets reader, TTL cache, price history, and fail-closed errors."""

from pathlib import Path

import pytest
from sqlalchemy import select

from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base, PriceHistory
from app.integrations.google_sheets import InMemorySheetsClient
from app.services.sheets_sync import (
    PriceServiceUnavailableError,
    ProductCatalogService,
    ProductNotFoundError,
)
from scripts.seed_products import seed_products


def _sample_sheet_rows() -> list[dict[str, object]]:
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
            "SKU": "OIL-WHL",
            "Product Name": "Ghani Mustard Oil",
            "Category": "Wholesale",
            "Pack Size": "30-180 Liter",
            "Price": "Quotation",
            "Stock Status": "Available",
        },
        # Invalid row (negative price) must be skipped safely
        {
            "SKU": "BAD-SKU",
            "Product Name": "Invalid",
            "Category": "Retail",
            "Pack Size": "100g",
            "Price": -50,
            "Stock Status": "Available",
        },
    ]


@pytest.mark.asyncio
async def test_catalog_sync_price_history_cache_and_failure_handling(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/catalog.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    now = [100.0]
    sheets = InMemorySheetsClient(initial_catalog=_sample_sheet_rows())
    service = ProductCatalogService(
        sheets_client=sheets,
        session_factory=session_factory,
        cache_ttl_seconds=60,
        clock=lambda: now[0],
    )

    # Initial sync skips malformed row and caches valid ones
    result = await service.refresh_catalog()
    assert result.synced_count == 2
    assert result.skipped_rows == 1
    assert result.source == "google_sheets"

    oil_1l = await service.get_product("oil-1l")
    assert oil_1l.price_bdt == 240
    assert oil_1l.is_quotation_only is False

    wholesale = await service.get_product("OIL-WHL")
    assert wholesale.is_quotation_only is True
    assert wholesale.price_bdt is None

    with pytest.raises(ProductNotFoundError):
        await service.get_product("UNKNOWN-SKU")

    # Within TTL, refresh returns from cache
    cached_res = await service.refresh_catalog()
    assert cached_res.source == "cache"

    # Update price in sheet and advance clock past TTL
    sheets.sheets["Price_Catalog"][0]["Price"] = 255
    now[0] += 61.0
    updated_res = await service.refresh_catalog()
    assert updated_res.source == "google_sheets"
    assert updated_res.price_changes == 1
    assert (await service.get_product("OIL-1L")).price_bdt == 255

    # Verify price_history recorded both initial and updated prices
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(PriceHistory)
                .where(PriceHistory.product_sku == "OIL-1L")
                .order_by(PriceHistory.id.asc())
            )
        ).scalars().all()
        assert [(r.old_price_bdt, r.new_price_bdt) for r in rows] == [(None, 240), (240, 255)]

    # Expire cache and simulate Sheets API outage -> must fail closed (no stale price)
    now[0] += 65.0
    sheets.should_fail = True
    with pytest.raises(PriceServiceUnavailableError):
        await service.get_product("OIL-1L")

    await engine.dispose()


@pytest.mark.asyncio
async def test_seed_products_idempotent(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/seed.db"
    first_count = await seed_products(database_url=db_url)
    second_count = await seed_products(database_url=db_url)

    assert first_count == 6
    assert second_count == 0
