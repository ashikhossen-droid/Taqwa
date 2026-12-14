"""Daily business analytics and Telegram report formatting service."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Order, OrderItem, OrderStatus


@dataclass(frozen=True)
class DailyReportResult:
    """Aggregated business metrics for one calendar day."""

    report_date: str
    total_orders: int
    confirmed_orders: int
    delivered_orders: int
    cancelled_orders: int
    gross_sales_bdt: int
    delivery_expenses_bdt: int
    discounts_bdt: int
    pending_payments_bdt: int
    product_wise_sales: dict[str, dict[str, int]]


class AnalyticsService:
    """Computes accurate daily order, revenue, and product breakdown metrics."""

    async def generate_daily_report(
        self,
        session: AsyncSession,
        *,
        target_date: date | None = None,
    ) -> DailyReportResult:
        """Aggregate orders created on target_date (UTC)."""
        resolved_date = target_date or datetime.now(UTC).date()
        start_dt = datetime(resolved_date.year, resolved_date.month, resolved_date.day, tzinfo=UTC)
        end_dt = start_dt + timedelta(days=1)

        orders = (
            await session.execute(
                select(Order).where(Order.created_at >= start_dt, Order.created_at < end_dt)
            )
        ).scalars().all()

        active_orders = [o for o in orders if o.order_status != OrderStatus.CANCELLED]
        confirmed_count = sum(
            1
            for o in orders
            if o.order_status
            in {
                OrderStatus.CONFIRMED,
                OrderStatus.PROCESSING,
                OrderStatus.READY_TO_SHIP,
                OrderStatus.SHIPPED,
                OrderStatus.DELIVERED,
            }
        )
        delivered_count = sum(1 for o in orders if o.order_status == OrderStatus.DELIVERED)
        cancelled_count = sum(1 for o in orders if o.order_status == OrderStatus.CANCELLED)

        gross_sales = sum(o.total_bdt for o in active_orders)
        delivery_expenses = sum(o.delivery_charge for o in active_orders)
        discounts = sum(o.discount_bdt for o in active_orders)
        pending_payments = sum(
            o.total_bdt for o in active_orders if o.payment_status != "PAID"
        )

        order_ids = [o.order_id for o in active_orders]
        product_wise: dict[str, dict[str, int]] = {}
        if order_ids:
            items = (
                await session.execute(
                    select(OrderItem).where(OrderItem.order_id.in_(order_ids))
                )
            ).scalars().all()
            for item in items:
                bucket = product_wise.setdefault(
                    item.product_sku,
                    {"quantity": 0, "revenue_bdt": 0},
                )
                bucket["quantity"] += item.quantity
                bucket["revenue_bdt"] += item.line_total

        return DailyReportResult(
            report_date=resolved_date.isoformat(),
            total_orders=len(orders),
            confirmed_orders=confirmed_count,
            delivered_orders=delivered_count,
            cancelled_orders=cancelled_count,
            gross_sales_bdt=gross_sales,
            delivery_expenses_bdt=delivery_expenses,
            discounts_bdt=discounts,
            pending_payments_bdt=pending_payments,
            product_wise_sales=product_wise,
        )

    @staticmethod
    def format_telegram_report(report: DailyReportResult) -> str:
        """Render a Bengali daily business summary for Telegram owner alerts."""
        lines = [
            f"দৈনিক ব্যবসা রিপোর্ট — তাকওয়া মশলা বাজার ({report.report_date})",
            f"মোট অর্ডার: {report.total_orders}",
            f"কনফার্মড: {report.confirmed_orders} | ডেলিভার্ড: {report.delivered_orders} | "
            f"বাতিল: {report.cancelled_orders}",
            f"মোট বিক্রি: {report.gross_sales_bdt} টাকা",
            f"ডেলিভারি চার্জ: {report.delivery_expenses_bdt} টাকা | ছাড়: {report.discounts_bdt} টাকা",
            f"বকেয়া পেমেন্ট (COD/Unpaid): {report.pending_payments_bdt} টাকা",
        ]
        if report.product_wise_sales:
            lines.append("পণ্যভিত্তিক বিক্রি:")
            for sku, stats in sorted(report.product_wise_sales.items()):
                lines.append(
                    f"- {sku}: {stats['quantity']} পিস ({stats['revenue_bdt']} টাকা)"
                )
        return "\n".join(lines)
