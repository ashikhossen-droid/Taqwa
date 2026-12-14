"""Order, pricing calculation, and AI structured output schemas."""

from typing import Literal

from pydantic import BaseModel, Field


class OrderItemInput(BaseModel):
    """Validated order line item request."""

    sku: str = Field(min_length=1, max_length=64)
    quantity: int = Field(ge=1, le=500)


class OrderCalculationResult(BaseModel):
    """Deterministic Python-computed order pricing breakdown."""

    items: list[dict[str, object]]
    subtotal_bdt: int = Field(ge=0)
    delivery_charge: int = Field(ge=0)
    discount_bdt: int = Field(default=0, ge=0)
    total_bdt: int = Field(ge=0)
    delivery_zone: str


class AgentTurnOutput(BaseModel):
    """Structured response returned by the Gemini Messenger agent."""

    reply_text: str = Field(min_length=1)
    intent: Literal[
        "retail_inquiry",
        "wholesale_inquiry",
        "order_collection",
        "delivery_question",
        "support",
        "human_handoff",
    ]
    requires_human_handoff: bool = False
    handoff_reason: str | None = None
    confirmed_order_ids: list[str] = Field(default_factory=list)
    session_status: str = "BROWSING"
    tool_calls_executed: list[str] = Field(default_factory=list)
