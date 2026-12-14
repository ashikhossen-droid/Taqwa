"""Google Sheets integration adapter for TAQWA_MASALA_BUSINESS_DATABASE."""

import asyncio
import logging
from pathlib import Path
from typing import Any, Protocol

import gspread

from app.schemas.product import ProductCatalogEntry

logger = logging.getLogger(__name__)

MANAGEMENT_SHEETS = (
    "Price_Catalog",
    "Orders",
    "Customers",
    "Inventory",
    "Delivery_Tracking",
    "Price_History",
    "Daily_Reports",
)


class SheetsIntegrationError(RuntimeError):
    """Raised when Google Sheets cannot be read or written."""


class GoogleSheetsClient(Protocol):
    """Abstract interface for Google Sheets reads and writes."""

    async def read_price_catalog(self) -> list[dict[str, Any]]:
        """Read raw rows from the Price_Catalog worksheet."""
        ...

    async def append_row(self, sheet_name: str, row: list[Any]) -> None:
        """Append a row to a named worksheet."""
        ...


def parse_catalog_row(raw: dict[str, Any]) -> ProductCatalogEntry | None:
    """Parse and strictly validate one Price_Catalog row.

    Returns None when required identifiers are missing or price is malformed.
    """
    normalized = {str(k).strip().lower().replace(" ", "_"): v for k, v in raw.items()}
    sku = str(normalized.get("sku", "")).strip().upper()
    name = str(normalized.get("product_name", "")).strip()
    category = str(normalized.get("category", "")).strip()
    pack_size = str(normalized.get("pack_size", "")).strip()

    if not sku or not name or not category or not pack_size:
        return None

    stock_raw = str(normalized.get("stock_status", "Available")).strip().lower()
    is_available = stock_raw in {"available", "in_stock", "in stock", "true", "yes", "1"}

    price_raw = str(normalized.get("price", "")).strip()
    if price_raw.lower() in {"quotation", "quote", "negotiable"}:
        return ProductCatalogEntry(
            sku=sku,
            name=name,
            category=category,
            pack_size=pack_size,
            price_bdt=None,
            is_quotation_only=True,
            is_available=is_available,
        )

    try:
        price_val = int(float(price_raw))
    except (TypeError, ValueError):
        return None

    if price_val <= 0:
        return None

    return ProductCatalogEntry(
        sku=sku,
        name=name,
        category=category,
        pack_size=pack_size,
        price_bdt=price_val,
        is_quotation_only=False,
        is_available=is_available,
    )


class GSpreadSheetsClient:
    """Real Google Sheets adapter backed by gspread and a service account JSON file."""

    def __init__(
        self,
        *,
        service_account_file: str,
        spreadsheet_name: str = "TAQWA_MASALA_BUSINESS_DATABASE",
        spreadsheet_id: str = "",
    ) -> None:
        self._service_account_file = service_account_file
        self._spreadsheet_name = spreadsheet_name
        self._spreadsheet_id = spreadsheet_id

    def _open_spreadsheet(self) -> gspread.Spreadsheet:
        if not self._service_account_file:
            raise SheetsIntegrationError("GOOGLE_SERVICE_ACCOUNT_FILE is not configured.")
        cred_path = Path(self._service_account_file).expanduser()
        if not cred_path.exists():
            raise SheetsIntegrationError(f"Service account file not found: {cred_path}")

        client = gspread.service_account(filename=str(cred_path))
        if self._spreadsheet_id:
            return client.open_by_key(self._spreadsheet_id)
        return client.open(self._spreadsheet_name)

    def _read_catalog_sync(self) -> list[dict[str, Any]]:
        try:
            sheet = self._open_spreadsheet().worksheet("Price_Catalog")
            return sheet.get_all_records()
        except Exception as exc:
            raise SheetsIntegrationError(f"Failed reading Price_Catalog: {exc}") from exc

    def _append_row_sync(self, sheet_name: str, row: list[Any]) -> None:
        try:
            sheet = self._open_spreadsheet().worksheet(sheet_name)
            sheet.append_row(row, value_input_option="USER_ENTERED")
        except Exception as exc:
            raise SheetsIntegrationError(f"Failed appending row to {sheet_name}: {exc}") from exc

    async def read_price_catalog(self) -> list[dict[str, Any]]:
        """Fetch Price_Catalog records in a worker thread."""
        return await asyncio.to_thread(self._read_catalog_sync)

    async def append_row(self, sheet_name: str, row: list[Any]) -> None:
        """Append a row to the given worksheet in a worker thread."""
        await asyncio.to_thread(self._append_row_sync, sheet_name, row)


class InMemorySheetsClient:
    """In-memory Google Sheets mock adapter for local development and automated tests."""

    def __init__(self, initial_catalog: list[dict[str, Any]] | None = None) -> None:
        self.sheets: dict[str, list[Any]] = {name: [] for name in MANAGEMENT_SHEETS}
        self.sheets["Price_Catalog"] = list(initial_catalog or [])
        self.should_fail = False

    async def read_price_catalog(self) -> list[dict[str, Any]]:
        """Return simulated Price_Catalog rows or raise if failure mode is enabled."""
        if self.should_fail:
            raise SheetsIntegrationError("Simulated Google Sheets API outage.")
        return list(self.sheets["Price_Catalog"])

    async def append_row(self, sheet_name: str, row: list[Any]) -> None:
        """Store appended row in memory."""
        if self.should_fail:
            raise SheetsIntegrationError("Simulated Google Sheets write outage.")
        self.sheets.setdefault(sheet_name, []).append(row)


class DatabaseBackedSheetsClient:
    """Local SQLite-backed catalog reader for live testing before Sheets credentials are set."""

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    async def read_price_catalog(self) -> list[dict[str, Any]]:
        """Read seeded products from the local database as Price_Catalog rows."""
        from sqlalchemy import select

        from app.db.models import Product

        async with self._session_factory() as session:
            products = (await session.execute(select(Product))).scalars().all()
        return [
            {
                "SKU": p.sku,
                "Product Name": p.name,
                "Category": p.category,
                "Pack Size": p.pack_size,
                "Price": "Quotation" if p.is_quotation_only else p.price_bdt,
                "Stock Status": "Available" if p.is_available else "Out of Stock",
            }
            for p in products
        ]

    async def append_row(self, sheet_name: str, row: list[Any]) -> None:
        """No-op append when external Google Sheets is not yet configured."""
        logger.info("Local DB mode: skipped external Sheets append to %s", sheet_name)
