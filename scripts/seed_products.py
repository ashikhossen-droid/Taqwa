"""Seed initial TAQWA MASALA BAZAR products and starter inventory into SQLite."""

import asyncio

from sqlalchemy import select

from app.config import get_settings
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base, Inventory, PriceHistory, Product

DEFAULT_PRODUCTS = [
    {
        "sku": "OIL-1L",
        "name": "Ghani Mustard Oil",
        "category": "Retail",
        "pack_size": "1 Liter",
        "price_bdt": 240,
        "is_quotation_only": False,
        "initial_stock": 100,
    },
    {
        "sku": "OIL-2L",
        "name": "Ghani Mustard Oil",
        "category": "Retail",
        "pack_size": "2 Liter",
        "price_bdt": 470,
        "is_quotation_only": False,
        "initial_stock": 80,
    },
    {
        "sku": "OIL-5L",
        "name": "Ghani Mustard Oil",
        "category": "Retail",
        "pack_size": "5 Liter",
        "price_bdt": 1150,
        "is_quotation_only": False,
        "initial_stock": 50,
    },
    {
        "sku": "OIL-WHL",
        "name": "Ghani Mustard Oil",
        "category": "Wholesale",
        "pack_size": "30-180 Liter",
        "price_bdt": None,
        "is_quotation_only": True,
        "initial_stock": 500,
    },
    {
        "sku": "TUR-250",
        "name": "Turmeric Powder",
        "category": "Retail",
        "pack_size": "250g",
        "price_bdt": 120,
        "is_quotation_only": False,
        "initial_stock": 120,
    },
    {
        "sku": "CHL-250",
        "name": "Chili Powder",
        "category": "Retail",
        "pack_size": "250g",
        "price_bdt": 140,
        "is_quotation_only": False,
        "initial_stock": 120,
    },
]


async def seed_products(database_url: str | None = None) -> int:
    """Insert missing default products and inventory records. Returns count inserted."""
    resolved_url = database_url or get_settings().database_url
    engine = create_async_engine_from_url(resolved_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = create_session_factory(engine)
    inserted = 0
    async with session_factory() as session:
        for item in DEFAULT_PRODUCTS:
            exists = (
                await session.execute(select(Product).where(Product.sku == item["sku"]))
            ).scalar_one_or_none()
            if exists is not None:
                continue

            session.add(
                Product(
                    sku=item["sku"],
                    name=item["name"],
                    category=item["category"],
                    pack_size=item["pack_size"],
                    price_bdt=item["price_bdt"],
                    is_quotation_only=item["is_quotation_only"],
                    is_available=True,
                )
            )
            await session.flush()
            session.add(
                Inventory(
                    product_sku=item["sku"],
                    quantity_on_hand=item["initial_stock"],
                    reserved_quantity=0,
                    low_stock_threshold=10,
                )
            )
            if item["price_bdt"] is not None:
                session.add(
                    PriceHistory(
                        product_sku=item["sku"],
                        old_price_bdt=None,
                        new_price_bdt=item["price_bdt"],
                        changed_by="seed_products",
                    )
                )
            inserted += 1

        await session.commit()

    await engine.dispose()
    return inserted


if __name__ == "__main__":
    count = asyncio.run(seed_products())
    print(f"Seeded {count} new product(s).")
