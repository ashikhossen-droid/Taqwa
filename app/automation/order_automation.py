"""High-level order workflow automation orchestrator."""

from dataclasses import dataclass

from app.db.models import Order
from app.schemas.customer import CustomerDetailsInput
from app.schemas.order import OrderItemInput
from app.services.customer_service import CustomerService
from app.services.order_service import OrderService, OrderValidationError


@dataclass(frozen=True)
class CompletedOrderSummary:
    """Result returned when an order is drafted and confirmed."""

    order: Order
    bengali_receipt: str


class OrderAutomationWorkflow:
    """Coordinates CustomerService and OrderService for end-to-end COD orders."""

    def __init__(
        self,
        *,
        customer_service: CustomerService,
        order_service: OrderService,
    ) -> None:
        self._customers = customer_service
        self._orders = order_service

    async def process_checkout(
        self,
        *,
        psid: str | None,
        customer_details: CustomerDetailsInput,
        items: list[OrderItemInput],
        customer_approval: bool,
        whatsapp_opt_in: bool = False,
        source_event_id: str | None = None,
    ) -> CompletedOrderSummary:
        """Persist customer, reserve inventory, confirm order, and record consent."""
        if customer_approval is not True:
            raise OrderValidationError("Explicit customer approval is required to confirm order.")

        customer = await self._customers.upsert_customer_details(
            psid=psid,
            details=customer_details,
        )
        if whatsapp_opt_in:
            await self._customers.set_consent(
                customer_id=customer.id,
                channel="whatsapp",
                purpose="post_delivery_and_reorder",
                granted=True,
            )

        draft = await self._orders.create_order_draft(
            customer_id=customer.id,
            customer_details=customer_details,
            items=items,
            source_event_id=source_event_id,
        )
        confirmed = await self._orders.confirm_order(
            order_id=draft.order_id,
            customer_approval=customer_approval,
        )
        receipt = (
            f"আপনার অর্ডারটি সফলভাবে কনফার্ম হয়েছে! অর্ডার আইডি: {confirmed.order_id}। "
            f"মোট বিল (ডেলিভারি চার্জ {confirmed.delivery_charge} টাকা সহ): "
            f"{confirmed.total_bdt} টাকা (ক্যাশ অন ডেলিভারি)।"
        )
        return CompletedOrderSummary(order=confirmed, bengali_receipt=receipt)
