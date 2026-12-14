"""Product catalog synchronization, TTL cache, price history, and lookup service."""

import logging
import time
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog, PriceHistory, Product
from app.integrations.google_sheets import (
    GoogleSheetsClient,
    SheetsIntegrationError,
    parse_catalog_row,
)
from app.schemas.product import PriceRefreshResult, ProductCatalogEntry

logger = logging.getLogger(__name__)


class PriceServiceUnavailableError(RuntimeError):
    """Raised when verified live pricing cannot be confirmed."""


class ProductNotFoundError(LookupError):
    """Raised when a requested SKU does not exist in the verified catalog."""


class ProductCatalogService:
    """Manages Google Sheets catalog sync, TTL caching, and DB price history."""

    def __init__(
        self,
        *,
        sheets_client: GoogleSheetsClient,
        session_factory: async_sessionmaker[AsyncSession],
        cache_ttl_seconds: int = 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sheets_client = sheets_client
        self._session_factory = session_factory
        self._cache_ttl_seconds = cache_ttl_seconds
        self._clock = clock
        self._cache: dict[str, ProductCatalogEntry] = {}
        self._last_synced_at: float | None = None

    def is_cache_valid(self) -> bool:
        """Return True if cached catalog exists and is within TTL."""
        if self._last_synced_at is None or not self._cache:
            return False
        return (self._clock() - self._last_synced_at) < self._cache_ttl_seconds

    def invalidate_cache(self) -> None:
        """Force cache invalidation so next lookup refreshes from Google Sheets."""
        self._cache.clear()
        self._last_synced_at = None

    async def refresh_catalog(self, *, force: bool = False) -> PriceRefreshResult:
        """Fetch catalog from Google Sheets, update DB & price_history, and refresh cache."""
        if not force and self.is_cache_valid():
            return PriceRefreshResult(
                synced_count=len(self._cache),
                price_changes=0,
                skipped_rows=0,
                source="cache",
            )

        try:
            raw_rows = await self._sheets_client.read_price_catalog()
        except SheetsIntegrationError as exc:
            # Fail closed: clear expired cache so stale prices are never served as verified
            self.invalidate_cache()
            raise PriceServiceUnavailableError(
                "Verified product prices are temporarily unavailable."
            ) from exc

        parsed_entries: dict[str, ProductCatalogEntry] = {}
        skipped_rows = 0
        for row in raw_rows:
            entry = parse_catalog_row(row)
            if entry is None:
                skipped_rows += 1
                continue
            parsed_entries[entry.sku] = entry

        if not parsed_entries:
            self.invalidate_cache()
            raise PriceServiceUnavailableError("Catalog returned zero valid product entries.")

        price_changes = 0
        async with self._session_factory() as session:
            existing_result = await session.execute(select(Product))
            existing_by_sku = {p.sku: p for p in existing_result.scalars().all()}
            pending_history: list[PriceHistory] = []

            for entry in parsed_entries.values():
                existing = existing_by_sku.get(entry.sku)
                if existing is None:
                    session.add(
                        Product(
                            sku=entry.sku,
                            name=entry.name,
                            category=entry.category,
                            pack_size=entry.pack_size,
                            price_bdt=entry.price_bdt,
                            is_quotation_only=entry.is_quotation_only,
                            is_available=entry.is_available,
                        )
                    )
                    if entry.price_bdt is not None:
                        pending_history.append(
                            PriceHistory(
                                product_sku=entry.sku,
                                old_price_bdt=None,
                                new_price_bdt=entry.price_bdt,
                                changed_by="sheets_sync",
                            )
                        )
                else:
                    if existing.price_bdt != entry.price_bdt:
                        price_changes += 1
                        pending_history.append(
                            PriceHistory(
                                product_sku=entry.sku,
                                old_price_bdt=existing.price_bdt,
                                new_price_bdt=entry.price_bdt,
                                changed_by="sheets_sync",
                            )
                        )
                    existing.name = entry.name
                    existing.category = entry.category
                    existing.pack_size = entry.pack_size
                    existing.price_bdt = entry.price_bdt
                    existing.is_quotation_only = entry.is_quotation_only
                    existing.is_available = entry.is_available

            # Ensure new Product rows exist before inserting PriceHistory foreign keys
            await session.flush()
            session.add_all(pending_history)

            session.add(
                AuditLog(
                    actor="sheets_sync",
                    action="catalog_refreshed",
                    entity_type="product_catalog",
                    entity_id="Price_Catalog",
                    details_json=f"synced={len(parsed_entries)},changes={price_changes}",
                )
            )
            await session.commit()

        self._cache = parsed_entries
        self._last_synced_at = self._clock()
        return PriceRefreshResult(
            synced_count=len(parsed_entries),
            price_changes=price_changes,
            skipped_rows=skipped_rows,
            source="google_sheets",
        )

    async def get_product(self, sku: str) -> ProductCatalogEntry:
        """Look up a verified product by SKU, refreshing cache if expired."""
        normalized_sku = sku.strip().upper()
        if not self.is_cache_valid():
            await self.refresh_catalog(force=True)

        entry = self._cache.get(normalized_sku)
        if entry is None:
            raise ProductNotFoundError(f"Unknown product SKU: {normalized_sku}")
        return entry

    async def list_products(self, *, only_available: bool = False) -> list[ProductCatalogEntry]:
        """List all verified catalog products."""
        if not self.is_cache_valid():
            await self.refresh_catalog(force=True)
        items = list(self._cache.values())
        if only_available:
            items = [item for item in items if item.is_available]
        return items
