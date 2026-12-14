"""Authoritative order lifecycle service with price snapshots and stock protection."""

import logging
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog, Order, OrderItem, OrderStatus
from app.integrations.google_sheets import GoogleSheetsClient
from app.schemas.customer import CustomerDetailsInput
from app.schemas.order import OrderItemInput
from app.services.gemini_agent import compute_delivery_charge
from app.services.inventory_service import InventoryService
from app.services.payment_service import PaymentService
from app.services.sheets_sync import ProductCatalogService

logger = logging.getLogger(__name__)

VALID_STATUS_TRANSITIONS: dict[str, set[str]] = {
    OrderStatus.DRAFT: {
        OrderStatus.PENDING_CONFIRMATION,
        OrderStatus.CONFIRMED,
        OrderStatus.CANCELLED,
    },
    OrderStatus.PENDING_CONFIRMATION: {OrderStatus.CONFIRMED, OrderStatus.CANCELLED},
    OrderStatus.CONFIRMED: {OrderStatus.PROCESSING, OrderStatus.CANCELLED},
    OrderStatus.PROCESSING: {OrderStatus.READY_TO_SHIP, OrderStatus.CANCELLED},
    OrderStatus.READY_TO_SHIP: {OrderStatus.SHIPPED, OrderStatus.CANCELLED},
    OrderStatus.SHIPPED: {OrderStatus.DELIVERED, OrderStatus.RETURNED},
    OrderStatus.DELIVERED: {OrderStatus.RETURNED},
    OrderStatus.CANCELLED: set(),
    OrderStatus.RETURNED: set(),
}


class OrderValidationError(ValueError):
    """Raised when an order fails business validation or state transition rules."""


class DuplicateOrderError(ValueError):
    """Raised when an order with the same source_event_id already exists."""


class OrderService:
    """Manages order creation, validation, confirmation, cancellation, and Sheets sync."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        catalog_service: ProductCatalogService,
        sheets_client: GoogleSheetsClient | None = None,
        inventory_service: InventoryService | None = None,
        payment_service: PaymentService | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._catalog = catalog_service
        self._sheets = sheets_client
        self._inventory = inventory_service or InventoryService()
        self._payment = payment_service or PaymentService()

    async def create_order_draft(
        self,
        *,
        customer_id: int,
        customer_details: CustomerDetailsInput,
        items: list[OrderItemInput],
        discount_bdt: int = 0,
        payment_method: str = "COD",
        source_event_id: str | None = None,
    ) -> Order:
        """Create a validated DRAFT order, snapshot prices, and reserve stock atomically."""
        if not items:
            raise OrderValidationError("Order must include at least one item.")
        if discount_bdt < 0:
            raise OrderValidationError("Discount cannot be negative.")

        resolved_lines: list[dict[str, object]] = []
        subtotal = 0

        for req in items:
            product = await self._catalog.get_product(req.sku)
            if not product.is_available:
                raise OrderValidationError(f"Product {product.sku} is currently out of stock.")
            if product.is_quotation_only or product.price_bdt is None:
                raise OrderValidationError(
                    f"Product {product.sku} requires wholesale quotation and human approval."
                )
            line_total = product.price_bdt * req.quantity
            subtotal += line_total
            resolved_lines.append(
                {
                    "sku": product.sku,
                    "name": f"{product.name} ({product.pack_size})",
                    "quantity": req.quantity,
                    "unit_price": product.price_bdt,
                    "line_total": line_total,
                }
            )

        delivery_charge, _ = compute_delivery_charge(
            f"{customer_details.upazila}, {customer_details.district}"
        )
        total_bdt = max(subtotal + delivery_charge - discount_bdt, 0)
        order_id = f"TMB-{uuid4().hex[:8].upper()}"

        async with self._session_factory() as session:
            try:
                order = Order(
                    order_id=order_id,
                    customer_id=customer_id,
                    source_event_id=source_event_id,
                    customer_name=customer_details.customer_name,
                    phone=customer_details.phone,
                    district=customer_details.district,
                    upazila=customer_details.upazila,
                    full_address=customer_details.full_address,
                    subtotal_bdt=subtotal,
                    delivery_charge=delivery_charge,
                    discount_bdt=discount_bdt,
                    total_bdt=total_bdt,
                    payment_method=payment_method,
                    payment_status="UNPAID",
                    order_status=OrderStatus.DRAFT,
                    customer_confirmation=False,
                )
                session.add(order)
                await session.flush()

                for line in resolved_lines:
                    await self._inventory.reserve_stock(
                        session,
                        sku=str(line["sku"]),
                        quantity=int(line["quantity"]),  # type: ignore[arg-type]
                        order_id=order_id,
                    )
                    session.add(
                        OrderItem(
                            order_id=order_id,
                            product_sku=str(line["sku"]),
                            product_name=str(line["name"]),
                            quantity=int(line["quantity"]),  # type: ignore[arg-type]
                            unit_price=int(line["unit_price"]),  # type: ignore[arg-type]
                            line_total=int(line["line_total"]),  # type: ignore[arg-type]
                        )
                    )

                session.add(
                    AuditLog(
                        actor="order_service",
                        action="order_draft_created",
                        entity_type="order",
                        entity_id=order_id,
                    )
                )
                await session.commit()
                await session.refresh(order)
                return order
            except IntegrityError as exc:
                await session.rollback()
                raise DuplicateOrderError(
                    f"Duplicate order prevented for event {source_event_id}."
                ) from exc
            except Exception:
                await session.rollback()
                raise

    async def confirm_order(self, *, order_id: str, customer_approval: bool) -> Order:
        """Confirm an order only after explicit customer approval, then sync to Google Sheets."""
        if customer_approval is not True:
            raise OrderValidationError("Explicit customer approval is required to confirm order.")

        async with self._session_factory() as session:
            order = (
                await session.execute(select(Order).where(Order.order_id == order_id))
            ).scalar_one_or_none()
            if order is None:
                raise OrderValidationError(f"Order not found: {order_id}")
            if order.order_status not in {OrderStatus.DRAFT, OrderStatus.PENDING_CONFIRMATION}:
                raise OrderValidationError(
                    f"Cannot confirm order in status {order.order_status}."
                )

            order.customer_confirmation = True
            order.order_status = OrderStatus.CONFIRMED
            await self._payment.record_payment(
                session,
                order=order,
                method=order.payment_method,
                status="PENDING",
            )
            session.add(
                AuditLog(
                    actor="order_service",
                    action="order_confirmed",
                    entity_type="order",
                    entity_id=order_id,
                )
            )
            await session.commit()
            await session.refresh(order)

        if self._sheets is not None:
            try:
                await self._sheets.append_row(
                    "Orders",
                    [
                        order.order_id,
                        order.customer_name,
                        order.phone,
                        f"{order.upazila}, {order.district}",
                        order.subtotal_bdt,
                        order.delivery_charge,
                        order.total_bdt,
                        order.payment_method,
                        order.order_status,
                        datetime.now(UTC).isoformat(),
                    ],
                )
            except Exception as exc:
                logger.warning("Google Sheets sync failed for order %s: %s", order_id, exc)

        return order

    async def cancel_order(self, *, order_id: str, reason: str = "Cancelled") -> Order:
        """Cancel an order and atomically release reserved inventory."""
        async with self._session_factory() as session:
            order = (
                await session.execute(select(Order).where(Order.order_id == order_id))
            ).scalar_one_or_none()
            if order is None:
                raise OrderValidationError(f"Order not found: {order_id}")
            if OrderStatus.CANCELLED not in VALID_STATUS_TRANSITIONS.get(order.order_status, set()):
                raise OrderValidationError(
                    f"Order in status {order.order_status} cannot be cancelled."
                )

            items = (
                await session.execute(select(OrderItem).where(OrderItem.order_id == order_id))
            ).scalars().all()
            for item in items:
                await self._inventory.release_stock(
                    session,
                    sku=item.product_sku,
                    quantity=item.quantity,
                    order_id=order_id,
                )

            order.order_status = OrderStatus.CANCELLED
            session.add(
                AuditLog(
                    actor="order_service",
                    action="order_cancelled",
                    entity_type="order",
                    entity_id=order_id,
                    details_json=reason[:500],
                )
            )
            await session.commit()
            await session.refresh(order)
            return order

    async def update_status(self, *, order_id: str, new_status: OrderStatus) -> Order:
        """Transition an order along allowed lifecycle states."""
        async with self._session_factory() as session:
            order = (
                await session.execute(select(Order).where(Order.order_id == order_id))
            ).scalar_one_or_none()
            if order is None:
                raise OrderValidationError(f"Order not found: {order_id}")

            allowed = VALID_STATUS_TRANSITIONS.get(order.order_status, set())
            if new_status not in allowed:
                raise OrderValidationError(
                    f"Invalid order status transition: {order.order_status} -> {new_status}"
                )

            if new_status == OrderStatus.SHIPPED:
                items = (
                    await session.execute(select(OrderItem).where(OrderItem.order_id == order_id))
                ).scalars().all()
                for item in items:
                    await self._inventory.deduct_on_shipment(
                        session,
                        sku=item.product_sku,
                        quantity=item.quantity,
                        order_id=order_id,
                    )

            order.order_status = new_status
            session.add(
                AuditLog(
                    actor="order_service",
                    action="order_status_updated",
                    entity_type="order",
                    entity_id=order_id,
                    details_json=new_status,
                )
            )
            await session.commit()
            await session.refresh(order)
            return order
