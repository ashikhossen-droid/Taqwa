"""Payment recording and status update service."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog, Order, Payment


class PaymentService:
    """Manages payment records (COD or advance transfer) for orders."""

    async def record_payment(
        self,
        session: AsyncSession,
        *,
        order: Order,
        method: str = "COD",
        amount_bdt: int | None = None,
        status: str = "PENDING",
        reference: str | None = None,
    ) -> Payment:
        """Create a payment record and synchronize the order payment_status."""
        resolved_amount = order.total_bdt if amount_bdt is None else amount_bdt
        payment = Payment(
            order_id=order.order_id,
            method=method,
            amount_bdt=resolved_amount,
            status=status,
            reference=reference,
        )
        session.add(payment)

        if status == "PAID":
            order.payment_status = "PAID"
        elif status == "PARTIAL":
            order.payment_status = "PARTIAL"
        elif status == "REFUNDED":
            order.payment_status = "REFUNDED"
        else:
            order.payment_status = "UNPAID"

        session.add(
            AuditLog(
                actor="payment_service",
                action="payment_recorded",
                entity_type="order",
                entity_id=order.order_id,
                details_json=f"method={method},amount={resolved_amount},status={status}",
            )
        )
        return payment

    async def mark_paid(
        self,
        session: AsyncSession,
        *,
        order_id: str,
        reference: str | None = None,
    ) -> Order:
        """Mark an existing order as PAID."""
        order = (
            await session.execute(select(Order).where(Order.order_id == order_id))
        ).scalar_one()
        await self.record_payment(
            session,
            order=order,
            method=order.payment_method,
            status="PAID",
            reference=reference,
        )
        return order
