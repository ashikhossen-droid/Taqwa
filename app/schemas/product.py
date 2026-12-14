"""Product catalog schemas."""

from pydantic import BaseModel, Field


class ProductCatalogEntry(BaseModel):
    """Validated product catalog row."""

    sku: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    category: str = Field(min_length=1, max_length=64)
    pack_size: str = Field(min_length=1, max_length=64)
    price_bdt: int | None = Field(default=None, ge=0)
    is_quotation_only: bool = False
    is_available: bool = True


class PriceRefreshResult(BaseModel):
    """Summary returned after synchronizing product catalog from Google Sheets."""

    synced_count: int
    price_changes: int
    skipped_rows: int
    source: str
