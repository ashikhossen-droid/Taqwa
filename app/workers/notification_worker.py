"""Background notification dispatcher for owner alerts and low-stock checks."""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.inventory_service import InventoryService
from app.services.notification_service import NotificationService


async def run_low_stock_alert_check(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    notification_service: NotificationService,
    inventory_service: InventoryService | None = None,
) -> int:
    """Inspect inventory thresholds and notify owner of low-stock SKUs."""
    inv_service = inventory_service or InventoryService()
    async with session_factory() as session:
        low_items = await inv_service.list_low_stock(session)

    for item in low_items:
        available = max(item.quantity_on_hand - item.reserved_quantity, 0)
        await notification_service.notify_low_stock(
            sku=item.product_sku,
            available_qty=available,
        )
    return len(low_items)
