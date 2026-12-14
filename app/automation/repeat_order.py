"""Repeat-order reminder automation respecting consent, recency, and platform rules."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog, Consent, Customer, Delivery, MessageLog, Order, OrderStatus
from app.integrations.whatsapp import WhatsAppClient


class RepeatOrderAutomation:
    """Reminds eligible opted-in customers ~25-30 days after delivery if no reorder exists."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        whatsapp_client: WhatsAppClient,
        wait_days: int = 25,
    ) -> None:
        self._session_factory = session_factory
        self._whatsapp = whatsapp_client
        self._wait_days = wait_days

    async def process_due_reminders(self, *, now: datetime | None = None) -> int:
        """Send permitted repeat-order reminders to eligible customers without duplicates."""
        current_time = now or datetime.now(UTC)
        cutoff = current_time - timedelta(days=self._wait_days)
        sent_count = 0

        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(Delivery, Order, Customer)
                    .join(Order, Delivery.order_id == Order.order_id)
                    .join(Customer, Order.customer_id == Customer.id)
                    .where(
                        Delivery.delivery_status == "DELIVERED",
                        Delivery.delivered_at.is_not(None),
                        Delivery.delivered_at <= cutoff,
                    )
                )
            ).all()

            for delivery, order, customer in rows:
                marker = f"repeat_reminder:{order.order_id}"
                already_sent = (
                    await session.execute(
                        select(MessageLog.id).where(MessageLog.external_id == marker)
                    )
                ).scalar_one_or_none()
                if already_sent is not None:
                    continue

                # Skip if customer already placed another active order after this delivery
                newer_order = (
                    await session.execute(
                        select(Order.id).where(
                            Order.customer_id == customer.id,
                            Order.order_id != order.order_id,
                            Order.created_at > delivery.delivered_at,
                            Order.order_status != OrderStatus.CANCELLED,
                        )
                    )
                ).scalar_one_or_none()
                if newer_order is not None:
                    continue

                consent = (
                    await session.execute(
                        select(Consent).where(
                            Consent.customer_id == customer.id,
                            Consent.channel == "whatsapp",
                            Consent.purpose == "post_delivery_and_reorder",
                            Consent.granted.is_(True),
                        )
                    )
                ).scalar_one_or_none()
                if consent is None:
                    continue

                await self._whatsapp.send_template(
                    to_phone=order.phone,
                    template_name="taqwa_repeat_order_reminder_bn",
                    body_params=[order.customer_name],
                )
                session.add(
                    MessageLog(
                        customer_id=customer.id,
                        channel="whatsapp",
                        direction="outbound",
                        external_id=marker,
                        content=f"Repeat-order reminder sent for {order.order_id}",
                    )
                )
                session.add(
                    AuditLog(
                        actor="repeat_order_automation",
                        action="repeat_reminder_sent",
                        entity_type="order",
                        entity_id=order.order_id,
                    )
                )
                sent_count += 1

            await session.commit()

        return sent_count
