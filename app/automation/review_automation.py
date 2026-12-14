"""Post-delivery honest customer feedback automation respecting consent & rules."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog, Consent, Customer, Delivery, MessageLog, Order
from app.integrations.whatsapp import WhatsAppClient


class ReviewAutomation:
    """Sends a single polite review/feedback request 3 days after verified delivery."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        whatsapp_client: WhatsAppClient,
        review_url: str = "https://www.facebook.com/profile.php?id=61557340142102&sk=reviews",
    ) -> None:
        self._session_factory = session_factory
        self._whatsapp = whatsapp_client
        self._review_url = review_url

    async def process_due_reviews(self, *, now: datetime | None = None) -> int:
        """Send honest feedback requests for delivered orders >= 3 days old with consent."""
        current_time = now or datetime.now(UTC)
        cutoff = current_time - timedelta(days=3)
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

            for _delivery, order, customer in rows:
                marker = f"review_followup:{order.order_id}"
                already_sent = (
                    await session.execute(
                        select(MessageLog.id).where(MessageLog.external_id == marker)
                    )
                ).scalar_one_or_none()
                if already_sent is not None:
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
                    template_name="taqwa_honest_feedback_bn",
                    body_params=[order.customer_name, order.order_id, self._review_url],
                )
                session.add(
                    MessageLog(
                        customer_id=customer.id,
                        channel="whatsapp",
                        direction="outbound",
                        external_id=marker,
                        content=(
                            f"Honest feedback request sent for {order.order_id}: {self._review_url}"
                        ),
                    )
                )
                session.add(
                    AuditLog(
                        actor="review_automation",
                        action="review_request_sent",
                        entity_type="order",
                        entity_id=order.order_id,
                    )
                )
                sent_count += 1

            await session.commit()

        return sent_count
