"""Inventory management service with atomic reservation against overselling."""

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog, Inventory


class InsufficientStockError(ValueError):
    """Raised when requested quantity exceeds unreserved available stock."""


class InventoryService:
    """Atomic stock reservation, release, shipment deduction, and low-stock checks."""

    async def get_available_quantity(self, session: AsyncSession, sku: str) -> int:
        """Return available (unreserved) stock quantity for a SKU."""
        inv = (
            await session.execute(select(Inventory).where(Inventory.product_sku == sku))
        ).scalar_one_or_none()
        if inv is None:
            return 0
        return max(inv.quantity_on_hand - inv.reserved_quantity, 0)

    async def reserve_stock(
        self,
        session: AsyncSession,
        *,
        sku: str,
        quantity: int,
        order_id: str,
    ) -> None:
        """Atomically reserve stock inside an active transaction, preventing overselling."""
        if quantity <= 0:
            raise ValueError("Reservation quantity must be positive.")

        stmt = (
            update(Inventory)
            .where(
                Inventory.product_sku == sku,
                (Inventory.quantity_on_hand - Inventory.reserved_quantity) >= quantity,
            )
            .values(reserved_quantity=Inventory.reserved_quantity + quantity)
        )
        result = await session.execute(stmt)
        if result.rowcount == 0:
            available = await self.get_available_quantity(session, sku)
            raise InsufficientStockError(
                f"Insufficient stock for {sku}: requested {quantity}, available {available}."
            )

        session.add(
            AuditLog(
                actor="inventory_service",
                action="stock_reserved",
                entity_type="inventory",
                entity_id=sku,
                details_json=f"order={order_id},qty={quantity}",
            )
        )

    async def release_stock(
        self,
        session: AsyncSession,
        *,
        sku: str,
        quantity: int,
        order_id: str,
    ) -> None:
        """Release previously reserved stock back to available inventory."""
        if quantity <= 0:
            return
        stmt = (
            update(Inventory)
            .where(
                Inventory.product_sku == sku,
                Inventory.reserved_quantity >= quantity,
            )
            .values(reserved_quantity=Inventory.reserved_quantity - quantity)
        )
        await session.execute(stmt)
        session.add(
            AuditLog(
                actor="inventory_service",
                action="stock_released",
                entity_type="inventory",
                entity_id=sku,
                details_json=f"order={order_id},qty={quantity}",
            )
        )

    async def deduct_on_shipment(
        self,
        session: AsyncSession,
        *,
        sku: str,
        quantity: int,
        order_id: str,
    ) -> None:
        """Commit reserved stock deduction when parcel ships."""
        stmt = (
            update(Inventory)
            .where(
                Inventory.product_sku == sku,
                Inventory.reserved_quantity >= quantity,
                Inventory.quantity_on_hand >= quantity,
            )
            .values(
                quantity_on_hand=Inventory.quantity_on_hand - quantity,
                reserved_quantity=Inventory.reserved_quantity - quantity,
            )
        )
        result = await session.execute(stmt)
        if result.rowcount == 0:
            raise InsufficientStockError(f"Cannot deduct unreserved stock for {sku}.")
        session.add(
            AuditLog(
                actor="inventory_service",
                action="stock_deducted",
                entity_type="inventory",
                entity_id=sku,
                details_json=f"order={order_id},qty={quantity}",
            )
        )

    async def list_low_stock(self, session: AsyncSession) -> list[Inventory]:
        """Return inventory records at or below low_stock_threshold."""
        stmt = select(Inventory).where(
            (Inventory.quantity_on_hand - Inventory.reserved_quantity)
            <= Inventory.low_stock_threshold
        )
        return list((await session.execute(stmt)).scalars().all())
