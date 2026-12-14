"""Delivery management service with draft creation, owner approval, and tracking."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog, Delivery, Order, OrderStatus
from app.integrations.courier import CourierAdapter, ShipmentRequest
from app.schemas.customer import CustomerDetailsInput


class DeliveryValidationError(ValueError):
    """Raised when a shipment draft or dispatch violates validation or approval rules."""


class DeliveryService:
    """Manages shipment drafts, owner-approved parcel creation, and delivery status."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        courier_adapter: CourierAdapter,
    ) -> None:
        self._session_factory = session_factory
        self._courier = courier_adapter

    async def create_shipment_draft(self, *, order_id: str) -> Delivery:
        """Validate recipient info from a confirmed order and create a DRAFT delivery."""
        async with self._session_factory() as session:
            order = (
                await session.execute(select(Order).where(Order.order_id == order_id))
            ).scalar_one_or_none()
            if order is None:
                raise DeliveryValidationError(f"Order not found: {order_id}")
            if order.order_status not in {
                OrderStatus.CONFIRMED,
                OrderStatus.PROCESSING,
                OrderStatus.READY_TO_SHIP,
            }:
                raise DeliveryValidationError(
                    f"Cannot create shipment for order in status {order.order_status}."
                )

            # Validate recipient fields strictly before creating draft
            CustomerDetailsInput(
                customer_name=order.customer_name,
                phone=order.phone,
                district=order.district,
                upazila=order.upazila,
                full_address=order.full_address,
            )

            existing = (
                await session.execute(select(Delivery).where(Delivery.order_id == order_id))
            ).scalar_one_or_none()
            if existing is not None:
                return existing

            delivery = Delivery(
                order_id=order_id,
                courier_provider=self._courier.provider_name,
                delivery_status="DRAFT",
            )
            session.add(delivery)
            session.add(
                AuditLog(
                    actor="delivery_service",
                    action="shipment_draft_created",
                    entity_type="delivery",
                    entity_id=order_id,
                )
            )
            await session.commit()
            await session.refresh(delivery)
            return delivery

    async def dispatch_shipment(self, *, order_id: str, owner_approved: bool) -> Delivery:
        """Dispatch a drafted parcel only after explicit owner approval."""
        if owner_approved is not True:
            raise DeliveryValidationError("Owner approval is required before booking a parcel.")

        async with self._session_factory() as session:
            order = (
                await session.execute(select(Order).where(Order.order_id == order_id))
            ).scalar_one_or_none()
            delivery = (
                await session.execute(select(Delivery).where(Delivery.order_id == order_id))
            ).scalar_one_or_none()
            if order is None or delivery is None:
                raise DeliveryValidationError(f"Shipment draft not found for order: {order_id}")
            if delivery.tracking_id is not None:
                return delivery

            req = ShipmentRequest(
                order_id=order.order_id,
                recipient_name=order.customer_name,
                recipient_phone=order.phone,
                recipient_address=f"{order.full_address}, {order.upazila}, {order.district}",
                cod_amount_bdt=order.total_bdt if order.payment_status != "PAID" else 0,
            )

        result = await self._courier.create_parcel(req)

        async with self._session_factory() as session:
            delivery = (
                await session.execute(select(Delivery).where(Delivery.order_id == order_id))
            ).scalar_one()
            delivery.courier_provider = result.provider
            delivery.tracking_id = result.tracking_id
            delivery.delivery_status = result.status
            session.add(
                AuditLog(
                    actor="delivery_service",
                    action="parcel_booked",
                    entity_type="delivery",
                    entity_id=order_id,
                    details_json=f"provider={result.provider},tracking={result.tracking_id}",
                )
            )
            await session.commit()
            await session.refresh(delivery)
            return delivery

    async def update_delivery_status(self, *, order_id: str, status: str) -> Delivery:
        """Update courier delivery status and stamp delivered_at when DELIVERED."""
        async with self._session_factory() as session:
            delivery = (
                await session.execute(select(Delivery).where(Delivery.order_id == order_id))
            ).scalar_one_or_none()
            if delivery is None:
                raise DeliveryValidationError(f"Delivery not found for order: {order_id}")

            delivery.delivery_status = status
            if status.upper() == "DELIVERED":
                delivery.delivered_at = datetime.now(UTC)
                order = (
                    await session.execute(select(Order).where(Order.order_id == order_id))
                ).scalar_one_or_none()
                if order is not None and order.order_status == OrderStatus.SHIPPED:
                    order.order_status = OrderStatus.DELIVERED

            await session.commit()
            await session.refresh(delivery)
            return delivery
