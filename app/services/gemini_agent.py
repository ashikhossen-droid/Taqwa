"""Google GenAI (google-genai) Messenger agent, function tools, and local test backend."""

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from google import genai
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog, Inventory, Order, OrderItem, OrderStatus
from app.schemas.customer import CustomerDetailsInput, normalize_bengali_digits
from app.schemas.order import AgentTurnOutput, OrderItemInput
from app.services.owner_preferences import format_owner_instructions_block
from app.services.sheets_sync import (
    PriceServiceUnavailableError,
    ProductCatalogService,
    ProductNotFoundError,
)

logger = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"
BUSINESS_MODE_FILE = Path(__file__).resolve().parent.parent.parent / "data" / "business_mode.txt"
VALID_LAUNCH_MODES = {"prelaunch", "live"}

# Local Ishwardi/Pabna delivery charge matches the March 2024 page post (60 BDT);
# outside Pabna nationwide courier charge defaults to 120 BDT unless overridden.
LOCAL_DELIVERY_CHARGE_BDT = 60
NATIONWIDE_DELIVERY_CHARGE_BDT = 120


def get_effective_launch_mode(
    default_mode: str = "live",
    *,
    state_file: Path | None = None,
) -> str:
    """Resolve active business launch mode (`prelaunch` or `live`) cleanly."""
    if state_file is not None and state_file.exists():
        candidate = state_file.read_text(encoding="utf-8").strip().lower()
        if candidate in VALID_LAUNCH_MODES:
            return candidate
    normalized_default = default_mode.strip().lower()
    return normalized_default if normalized_default in VALID_LAUNCH_MODES else "live"


def set_effective_launch_mode(mode: str, *, state_file: Path | None = None) -> str:
    """Persist runtime business launch mode (`prelaunch` or `live`) to disk."""
    normalized = mode.strip().lower()
    if normalized in {"preorder", "pre-launch", "pre_launch", "upcoming"}:
        normalized = "prelaunch"
    if normalized not in VALID_LAUNCH_MODES:
        raise ValueError("Mode must be 'prelaunch' or 'live'.")
    target = state_file or BUSINESS_MODE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(normalized + "\n", encoding="utf-8")
    return normalized


def load_automation_skills() -> list[str]:
    """Load curated domain skill guides (page profile & seasonal calendar) cleanly."""
    skills: list[str] = []
    for fname in ("page_profile_research.md", "bangladesh_agriculture_season.md"):
        skill_path = SKILLS_DIR / fname
        if skill_path.exists():
            skills.append(skill_path.read_text(encoding="utf-8").strip())
    return skills


def load_system_instructions(launch_mode: str | None = None) -> str:
    """Load combined system prompt, business rules, domain skills, and pre-launch rules."""
    system_text = (PROMPTS_DIR / "system_prompt.txt").read_text(encoding="utf-8").strip()
    rules_text = (PROMPTS_DIR / "business_rules.txt").read_text(encoding="utf-8").strip()
    parts = [system_text, rules_text, *load_automation_skills()]
    mode = launch_mode or get_effective_launch_mode()
    prelaunch_path = PROMPTS_DIR / "prelaunch_rules.txt"
    if mode == "prelaunch" and prelaunch_path.exists():
        parts.append(prelaunch_path.read_text(encoding="utf-8").strip())
    owner_block = format_owner_instructions_block()
    if owner_block:
        parts.append(owner_block)
    return "\n\n".join(parts)


def compute_delivery_charge(location: str) -> tuple[int, str]:
    """Deterministic Python delivery charge calculation by district/upazila."""
    normalized = location.strip().lower()
    local_keywords = ("ishwardi", "ishurdi", "pabna", "ঈশ্বরদী", "পাবনা")
    if any(keyword in normalized for keyword in local_keywords):
        return LOCAL_DELIVERY_CHARGE_BDT, "Ishwardi / Pabna Local"
    return NATIONWIDE_DELIVERY_CHARGE_BDT, "Nationwide Courier (COD)"


def build_tool_declarations() -> list[dict[str, Any]]:
    """Return Interactions API function declarations for all 9 controlled tools."""
    return [
        {
            "type": "function",
            "name": "get_product_price",
            "description": "Fetch verified live price for a SKU from the approved catalog.",
            "parameters": {
                "type": "object",
                "properties": {"sku": {"type": "string"}},
                "required": ["sku"],
            },
        },
        {
            "type": "function",
            "name": "get_product_availability",
            "description": "Check verified stock availability for a SKU.",
            "parameters": {
                "type": "object",
                "properties": {"sku": {"type": "string"}},
                "required": ["sku"],
            },
        },
        {
            "type": "function",
            "name": "get_delivery_charge",
            "description": "Calculate delivery charge in BDT for a district/upazila.",
            "parameters": {
                "type": "object",
                "properties": {"location": {"type": "string"}},
                "required": ["location"],
            },
        },
        {
            "type": "function",
            "name": "calculate_order_total",
            "description": "Calculate exact subtotal, delivery charge, and total BDT in Python.",
            "parameters": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "sku": {"type": "string"},
                                "quantity": {"type": "integer"},
                            },
                            "required": ["sku", "quantity"],
                        },
                    },
                    "location": {"type": "string"},
                },
                "required": ["items", "location"],
            },
        },
        {
            "type": "function",
            "name": "create_order_draft",
            "description": "Create a validated DRAFT order in the database.",
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_data": {"type": "object"},
                    "items": {"type": "array", "items": {"type": "object"}},
                },
                "required": ["customer_data", "items"],
            },
        },
        {
            "type": "function",
            "name": "validate_order",
            "description": (
                "Validate an existing order draft's customer details, stock, and totals."
            ),
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
        {
            "type": "function",
            "name": "request_order_confirmation",
            "description": "Move a validated draft order to PENDING_CONFIRMATION.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
        {
            "type": "function",
            "name": "confirm_order",
            "description": "Confirm an order only when explicit customer_approval is True.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "customer_approval": {"type": "boolean"},
                },
                "required": ["order_id", "customer_approval"],
            },
        },
        {
            "type": "function",
            "name": "request_human_handoff",
            "description": "Transfer the conversation to a human owner with a reason.",
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string"}},
                "required": ["reason"],
            },
        },
    ]


class AgentToolkit:
    """Controlled Python tool implementations invoked on behalf of the AI agent."""

    def __init__(
        self,
        *,
        catalog_service: ProductCatalogService,
        session_factory: async_sessionmaker[AsyncSession],
        customer_id: int,
        launch_mode: str = "live",
        mode_file: Path | None = None,
    ) -> None:
        self._catalog = catalog_service
        self._session_factory = session_factory
        self._customer_id = customer_id
        self._launch_mode = launch_mode
        self._mode_file = mode_file
        self.executed_tools: list[str] = []
        self.handoff_reason: str | None = None
        self.confirmed_order_ids: list[str] = []

    async def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Dispatch a tool call safely with strict argument validation."""
        self.executed_tools.append(name)
        handlers = {
            "get_product_price": self._tool_get_product_price,
            "get_product_availability": self._tool_get_product_availability,
            "get_delivery_charge": self._tool_get_delivery_charge,
            "calculate_order_total": self._tool_calculate_order_total,
            "create_order_draft": self._tool_create_order_draft,
            "validate_order": self._tool_validate_order,
            "request_order_confirmation": self._tool_request_order_confirmation,
            "confirm_order": self._tool_confirm_order,
            "request_human_handoff": self._tool_request_human_handoff,
        }
        handler = handlers.get(name)
        if handler is None:
            return {"ok": False, "error": f"Unknown tool: {name}"}

        try:
            return await handler(arguments)
        except PriceServiceUnavailableError as exc:
            return {"ok": False, "error": str(exc), "price_unavailable": True}
        except ProductNotFoundError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def _tool_get_product_price(self, args: dict[str, Any]) -> dict[str, Any]:
        product = await self._catalog.get_product(str(args.get("sku", "")))
        mode = get_effective_launch_mode(self._launch_mode, state_file=self._mode_file)
        result: dict[str, Any] = {
            "ok": True,
            "sku": product.sku,
            "name": product.name,
            "category": product.category,
            "pack_size": product.pack_size,
            "price_bdt": product.price_bdt,
            "is_quotation_only": product.is_quotation_only,
            "is_available": product.is_available,
            "launch_mode": mode,
            "ready_stock_now": mode != "prelaunch",
            "pre_order_open": True,
        }
        if mode == "prelaunch":
            result["note"] = (
                "Pre-launch mode active: ready stock is NOT available yet and NO orders are being "
                "taken right now (do NOT disclose month counts; say we are launching very soon). "
                "Share this only as reference price, converse warmly like a human, and ask for "
                "their valuable feedback/opinion."
            )
        return result

    async def _tool_get_product_availability(self, args: dict[str, Any]) -> dict[str, Any]:
        product = await self._catalog.get_product(str(args.get("sku", "")))
        mode = get_effective_launch_mode(self._launch_mode, state_file=self._mode_file)
        async with self._session_factory() as session:
            inv = (
                await session.execute(
                    select(Inventory).where(Inventory.product_sku == product.sku)
                )
            ).scalar_one_or_none()
        available_qty = (
            max(inv.quantity_on_hand - inv.reserved_quantity, 0) if inv is not None else None
        )
        if mode == "prelaunch":
            return {
                "ok": True,
                "sku": product.sku,
                "launch_mode": mode,
                "ready_stock_now": False,
                "pre_order_open": True,
                "is_available": False,
                "available_quantity": 0,
                "note": (
                    "We are launching very soon; do NOT disclose how many months away and do NOT "
                    "take or confirm any order right now. Discuss warmly, say their opinion is "
                    "very important to us, and invite them to follow the Page."
                ),
            }
        return {
            "ok": True,
            "sku": product.sku,
            "launch_mode": mode,
            "ready_stock_now": True,
            "pre_order_open": True,
            "is_available": product.is_available and (available_qty is None or available_qty > 0),
            "available_quantity": available_qty,
        }

    async def _tool_get_delivery_charge(self, args: dict[str, Any]) -> dict[str, Any]:
        location = str(args.get("location", "")).strip()
        if not location:
            return {"ok": False, "error": "Location is required."}
        charge, zone = compute_delivery_charge(location)
        return {"ok": True, "location": location, "delivery_charge_bdt": charge, "zone": zone}

    async def _tool_calculate_order_total(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_items = args.get("items") or []
        location = str(args.get("location", "")).strip()
        if not raw_items or not location:
            return {"ok": False, "error": "Both items and location are required."}

        validated_items = [OrderItemInput.model_validate(item) for item in raw_items]
        line_items: list[dict[str, Any]] = []
        subtotal = 0

        for req in validated_items:
            product = await self._catalog.get_product(req.sku)
            if not product.is_available:
                return {"ok": False, "error": f"Product {product.sku} is currently out of stock."}
            if product.is_quotation_only or product.price_bdt is None:
                return {
                    "ok": False,
                    "error": f"Product {product.sku} requires a wholesale quotation.",
                    "requires_human_handoff": True,
                }
            line_total = product.price_bdt * req.quantity
            subtotal += line_total
            line_items.append(
                {
                    "sku": product.sku,
                    "name": product.name,
                    "pack_size": product.pack_size,
                    "quantity": req.quantity,
                    "unit_price": product.price_bdt,
                    "line_total": line_total,
                }
            )

        delivery_charge, zone = compute_delivery_charge(location)
        return {
            "ok": True,
            "items": line_items,
            "subtotal_bdt": subtotal,
            "delivery_charge": delivery_charge,
            "discount_bdt": 0,
            "total_bdt": subtotal + delivery_charge,
            "delivery_zone": zone,
        }

    async def _tool_create_order_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        customer_data = CustomerDetailsInput.model_validate(args.get("customer_data") or {})
        calc = await self._tool_calculate_order_total(
            {
                "items": args.get("items") or [],
                "location": f"{customer_data.upazila}, {customer_data.district}",
            }
        )
        if not calc.get("ok"):
            return calc

        order_id = f"TMB-{uuid4().hex[:8].upper()}"
        async with self._session_factory() as session:
            order = Order(
                order_id=order_id,
                customer_id=self._customer_id,
                customer_name=customer_data.customer_name,
                phone=customer_data.phone,
                district=customer_data.district,
                upazila=customer_data.upazila,
                full_address=customer_data.full_address,
                subtotal_bdt=calc["subtotal_bdt"],
                delivery_charge=calc["delivery_charge"],
                discount_bdt=0,
                total_bdt=calc["total_bdt"],
                order_status=OrderStatus.DRAFT,
                customer_confirmation=False,
            )
            session.add(order)
            await session.flush()

            for item in calc["items"]:
                session.add(
                    OrderItem(
                        order_id=order_id,
                        product_sku=item["sku"],
                        product_name=item["name"],
                        quantity=item["quantity"],
                        unit_price=item["unit_price"],
                        line_total=item["line_total"],
                    )
                )
            await session.commit()

        return {"ok": True, "order_id": order_id, **calc}

    async def _tool_validate_order(self, args: dict[str, Any]) -> dict[str, Any]:
        order_id = str(args.get("order_id", "")).strip()
        async with self._session_factory() as session:
            order = (
                await session.execute(select(Order).where(Order.order_id == order_id))
            ).scalar_one_or_none()
            if order is None:
                return {"ok": False, "error": f"Order not found: {order_id}"}
            items = (
                await session.execute(select(OrderItem).where(OrderItem.order_id == order_id))
            ).scalars().all()
            if not items:
                return {"ok": False, "error": "Order has no line items."}
            return {
                "ok": True,
                "order_id": order.order_id,
                "order_status": order.order_status,
                "total_bdt": order.total_bdt,
            }

    async def _tool_request_order_confirmation(self, args: dict[str, Any]) -> dict[str, Any]:
        order_id = str(args.get("order_id", "")).strip()
        async with self._session_factory() as session:
            order = (
                await session.execute(select(Order).where(Order.order_id == order_id))
            ).scalar_one_or_none()
            if order is None:
                return {"ok": False, "error": f"Order not found: {order_id}"}
            if order.order_status != OrderStatus.DRAFT:
                return {"ok": False, "error": f"Invalid transition from {order.order_status}"}
            order.order_status = OrderStatus.PENDING_CONFIRMATION
            await session.commit()
        return {"ok": True, "order_id": order_id, "order_status": OrderStatus.PENDING_CONFIRMATION}

    async def _tool_confirm_order(self, args: dict[str, Any]) -> dict[str, Any]:
        order_id = str(args.get("order_id", "")).strip()
        approved = args.get("customer_approval") is True
        if not approved:
            return {"ok": False, "error": "Explicit customer approval is required to confirm."}

        async with self._session_factory() as session:
            order = (
                await session.execute(select(Order).where(Order.order_id == order_id))
            ).scalar_one_or_none()
            if order is None:
                return {"ok": False, "error": f"Order not found: {order_id}"}
            if order.order_status not in {OrderStatus.DRAFT, OrderStatus.PENDING_CONFIRMATION}:
                return {"ok": False, "error": f"Cannot confirm order in {order.order_status}"}
            order.customer_confirmation = True
            order.order_status = OrderStatus.CONFIRMED
            session.add(
                AuditLog(
                    actor="ai_agent_tool",
                    action="order_confirmed",
                    entity_type="order",
                    entity_id=order_id,
                )
            )
            await session.commit()
        if order_id not in self.confirmed_order_ids:
            self.confirmed_order_ids.append(order_id)
        return {"ok": True, "order_id": order_id, "order_status": OrderStatus.CONFIRMED}

    async def _tool_request_human_handoff(self, args: dict[str, Any]) -> dict[str, Any]:
        reason = str(args.get("reason", "Customer requested human support.")).strip()
        self.handoff_reason = reason
        async with self._session_factory() as session:
            session.add(
                AuditLog(
                    actor="ai_agent_tool",
                    action="human_handoff_requested",
                    entity_type="customer",
                    entity_id=str(self._customer_id),
                    details_json=reason,
                )
            )
            await session.commit()
        return {"ok": True, "handoff": True, "reason": reason}


class GeminiBackend(Protocol):
    """Protocol for Gemini conversation backends."""

    async def generate_turn(
        self,
        *,
        user_message: str,
        history: list[dict[str, str]],
        previous_interaction_id: str | None,
        toolkit: AgentToolkit,
    ) -> tuple[AgentTurnOutput, str | None]:
        """Generate a structured turn response and optional new interaction ID."""
        ...


class GoogleGenAIBackend:
    """Production Google GenAI Interactions API backend using google-genai >= 3.5.0."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-4-hydrogen",
        fallback_model: str = "gemini-3.5-flash-lite",
        launch_mode: str = "prelaunch",
        mode_file: Path | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("GEMINI_API_KEY is required for GoogleGenAIBackend.")
        self._client = genai.Client(api_key=api_key)
        self._model = model
        self._fallback_model = fallback_model
        self._launch_mode = launch_mode
        self._mode_file = mode_file
        self._tools = build_tool_declarations()

    def _run_sync(
        self,
        *,
        user_message: str,
        history: list[dict[str, str]],
        previous_interaction_id: str | None,
        toolkit: AgentToolkit,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[AgentTurnOutput, str | None]:
        active_instructions = load_system_instructions(
            get_effective_launch_mode(self._launch_mode, state_file=self._mode_file)
        )
        turn_input: Any = user_message
        if previous_interaction_id is None and history:
            transcript = "\n".join(f"{h['role']}: {h['text']}" for h in history[-8:])
            turn_input = f"Previous conversation:\n{transcript}\n\nCustomer: {user_message}"

        kwargs: dict[str, Any] = {
            "model": self._model,
            "input": turn_input,
            "system_instruction": active_instructions,
            "tools": self._tools,
        }
        if previous_interaction_id:
            kwargs["previous_interaction_id"] = previous_interaction_id

        active_model = self._model
        try:
            interaction = self._client.interactions.create(**kwargs)
        except Exception:
            # Recover cleanly with DB transcript or fallback model if primary is busy/expired
            kwargs.pop("previous_interaction_id", None)
            transcript = "\n".join(f"{h['role']}: {h['text']}" for h in history[-8:])
            kwargs["input"] = (
                f"Previous conversation:\n{transcript}\n\nCustomer: {user_message}"
                if transcript
                else user_message
            )
            try:
                interaction = self._client.interactions.create(**kwargs)
            except Exception:
                if self._fallback_model and self._fallback_model != self._model:
                    active_model = self._fallback_model
                    kwargs["model"] = active_model
                    interaction = self._client.interactions.create(**kwargs)
                else:
                    raise

        # Tool-call loop (bounded to 5 iterations)
        for _ in range(5):
            steps = getattr(interaction, "steps", None) or []
            function_calls = [s for s in steps if getattr(s, "type", None) == "function_call"]
            if not function_calls:
                break

            tool_results = []
            for fc in function_calls:
                args = fc.arguments if isinstance(fc.arguments, dict) else {}
                fut = asyncio.run_coroutine_threadsafe(toolkit.execute(fc.name, args), loop)
                result = fut.result(timeout=15)
                tool_results.append(
                    {
                        "type": "function_result",
                        "call_id": fc.id,
                        "name": fc.name,
                        "result": json.dumps(result, ensure_ascii=False),
                    }
                )

            interaction = self._client.interactions.create(
                model=active_model,
                previous_interaction_id=interaction.id,
                input=tool_results,
                system_instruction=active_instructions,
                tools=self._tools,
            )

        reply = getattr(interaction, "output_text", None) or (
            "দুঃখিত, এই মুহূর্তে উত্তর তৈরি করতে সমস্যা হচ্ছে। অনুগ্রহ করে +880 1764-764129 নম্বরে যোগাযোগ করুন।"
        )
        handoff = toolkit.handoff_reason is not None
        output = AgentTurnOutput(
            reply_text=reply,
            intent="human_handoff" if handoff else "retail_inquiry",
            requires_human_handoff=handoff,
            handoff_reason=toolkit.handoff_reason,
            confirmed_order_ids=list(toolkit.confirmed_order_ids),
            session_status="HUMAN_HANDOFF" if handoff else "BROWSING",
            tool_calls_executed=list(toolkit.executed_tools),
        )
        return output, getattr(interaction, "id", None)

    async def generate_turn(
        self,
        *,
        user_message: str,
        history: list[dict[str, str]],
        previous_interaction_id: str | None,
        toolkit: AgentToolkit,
    ) -> tuple[AgentTurnOutput, str | None]:
        """Run Google GenAI interaction turn in a worker thread."""
        loop = asyncio.get_running_loop()
        return await asyncio.to_thread(
            self._run_sync,
            user_message=user_message,
            history=history,
            previous_interaction_id=previous_interaction_id,
            toolkit=toolkit,
            loop=loop,
        )


class RuleBasedMockGeminiBackend:
    """Deterministic local Bengali/English simulator for zero-cost testing without API keys."""

    async def generate_turn(
        self,
        *,
        user_message: str,
        history: list[dict[str, str]],
        previous_interaction_id: str | None,
        toolkit: AgentToolkit,
    ) -> tuple[AgentTurnOutput, str | None]:
        normalized = normalize_bengali_digits(user_message).lower()
        interaction_id = previous_interaction_id or f"mock-int-{uuid4().hex[:8]}"

        handoff_triggers = (
            "অভিযোগ",
            "নষ্ট",
            "ভেজাল",
            "টাকা ফেরত",
            "refund",
            "complaint",
            "মানুষ",
            "এডমিন",
            "owner",
        )
        if any(word in normalized for word in handoff_triggers):
            await toolkit.execute(
                "request_human_handoff",
                {"reason": f"Customer escalation triggered: {user_message[:100]}"},
            )
            return (
                AgentTurnOutput(
                    reply_text=(
                        "আপনার বিষয়টি গুরুত্বের সাথে দেখা হচ্ছে। আমি সরাসরি আমাদের পেজ অ্যাডমিনের "
                        "কাছে হস্তান্তর করছি—শীঘ্রই +880 1764-764129 থেকে যোগাযোগ করা হবে।"
                    ),
                    intent="human_handoff",
                    requires_human_handoff=True,
                    handoff_reason=toolkit.handoff_reason,
                    session_status="HUMAN_HANDOFF",
                    tool_calls_executed=list(toolkit.executed_tools),
                ),
                interaction_id,
            )

        wholesale_triggers = ("পাইকারি", "পাইকারী", "wholesale", "৩০", "৫০", "১০০", "মণ", "ড্রাম")
        if any(word in normalized for word in wholesale_triggers):
            quote = await toolkit.execute("get_product_price", {"sku": "OIL-WHL"})
            if not quote.get("ok"):
                return (
                    AgentTurnOutput(
                        reply_text="দুঃখিত, এই মুহূর্তে লাইভ মূল্য তালিকা যাচাই করা যাচ্ছে না।",
                        intent="wholesale_inquiry",
                        session_status="BROWSING",
                        tool_calls_executed=list(toolkit.executed_tools),
                    ),
                    interaction_id,
                )
            await toolkit.execute(
                "request_human_handoff",
                {"reason": "Wholesale quotation inquiry (30-180L)."},
            )
            return (
                AgentTurnOutput(
                    reply_text=(
                        "আমাদের খাঁটি ঘানির সরিষার তেল পাইকারি (৩০–১৮০ লিটার) কোটেশনের মাধ্যমে দেওয়া হয়। "
                        "কত লিটার লাগবে জানালে আমাদের প্রতিনিধি সরাসরি আজকের বাজারদর জানাবেন।"
                    ),
                    intent="wholesale_inquiry",
                    requires_human_handoff=True,
                    handoff_reason=toolkit.handoff_reason,
                    session_status="HUMAN_HANDOFF",
                    tool_calls_executed=list(toolkit.executed_tools),
                ),
                interaction_id,
            )

        # Detect product SKU from Bengali/English/transliterated variations
        sku = self._detect_sku(normalized)
        if sku is not None:
            price_res = await toolkit.execute("get_product_price", {"sku": sku})
            if not price_res.get("ok"):
                return (
                    AgentTurnOutput(
                        reply_text=(
                            "দুঃখিত, এই মুহূর্তে পণ্যের যাচাইকৃত বর্তমান দাম পাওয়া যাচ্ছে না। "
                            "একটু পর আবার চেষ্টা করুন অথবা +880 1764-764129 নম্বরে কল করুন।"
                        ),
                        intent="retail_inquiry",
                        session_status="BROWSING",
                        tool_calls_executed=list(toolkit.executed_tools),
                    ),
                    interaction_id,
                )

            stock_res = await toolkit.execute("get_product_availability", {"sku": sku})
            if not stock_res.get("is_available"):
                return (
                    AgentTurnOutput(
                        reply_text=(
                            f"দুঃখিত, {price_res['name']} ({price_res['pack_size']}) স্টকে নেই।"
                        ),
                        intent="retail_inquiry",
                        session_status="BROWSING",
                        tool_calls_executed=list(toolkit.executed_tools),
                    ),
                    interaction_id,
                )

            qty_match = re.search(r"\b(\d+)\b", normalized)
            qty = int(qty_match.group(1)) if qty_match and "লিটার" not in normalized else 1
            location = "ঈশ্বরদী" if ("ঈশ্বরদী" in normalized or "পাবনা" in normalized) else "ঢাকা"
            calc_res = await toolkit.execute(
                "calculate_order_total",
                {"items": [{"sku": sku, "quantity": qty}], "location": location},
            )
            if not calc_res.get("ok"):
                return (
                    AgentTurnOutput(
                        reply_text=f"দুঃখিত: {calc_res.get('error')}",
                        intent="retail_inquiry",
                        session_status="BROWSING",
                        tool_calls_executed=list(toolkit.executed_tools),
                    ),
                    interaction_id,
                )

            reply = (
                f"তাকওয়া মশলা বাজারে স্বাগতম! {price_res['name']} ({price_res['pack_size']}) "
                f"এর বর্তমান দাম {price_res['price_bdt']} টাকা। "
                f"ডেলিভারি চার্জ {calc_res['delivery_charge']} "
                f"টাকা ({calc_res['delivery_zone']})। অর্ডার করতে নাম, ফোন ও ঠিকানা দিন।"
            )
            return (
                AgentTurnOutput(
                    reply_text=reply,
                    intent="retail_inquiry",
                    session_status="COLLECTING_DETAILS",
                    tool_calls_executed=list(toolkit.executed_tools),
                ),
                interaction_id,
            )

        if any(w in normalized for w in ("ডেলিভারি", "delivery", "কুরিয়ার", "ভাড়া")):
            loc = "ঈশ্বরদী" if ("ঈশ্বরদী" in normalized or "পাবনা" in normalized) else "ঢাকা"
            deliv = await toolkit.execute("get_delivery_charge", {"location": loc})
            return (
                AgentTurnOutput(
                    reply_text=(
                        f"{deliv['zone']}-এ ক্যাশ অন ডেলিভারি চার্জ {deliv['delivery_charge_bdt']} টাকা।"
                    ),
                    intent="delivery_question",
                    session_status="BROWSING",
                    tool_calls_executed=list(toolkit.executed_tools),
                ),
                interaction_id,
            )

        return (
            AgentTurnOutput(
                reply_text=(
                    "আসসালামু আলাইকুম! তাকওয়া মশলা বাজারে স্বাগতম। আমাদের কাছে খাঁটি ঘানির সরিষার তেল "
                    "(১, ২ ও ৫ লিটার) এবং খাঁটি হলুদ ও মরিচ গুঁড়া আছে। কোনটি লাগবে জানাবেন?"
                ),
                intent="retail_inquiry",
                session_status="BROWSING",
                tool_calls_executed=list(toolkit.executed_tools),
            ),
            interaction_id,
        )

    @staticmethod
    def _detect_sku(normalized: str) -> str | None:
        if any(k in normalized for k in ("হলুদ", "turmeric", "holud")):
            return "TUR-250"
        if any(k in normalized for k in ("মরিচ", "chili", "morich")):
            return "CHL-250"
        oil_words = ("সরিষা", "তেল", "sorisha", "shorisha", "mustard", "oil", "tel")
        if any(k in normalized for k in oil_words):
            if "5" in normalized:
                return "OIL-5L"
            if "2" in normalized:
                return "OIL-2L"
            return "OIL-1L"
        return None
