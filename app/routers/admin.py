"""Authenticated admin endpoints for orders, products, reports, and system health."""

import hmac
from dataclasses import asdict
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.database import get_db_session
from app.db.models import (
    AuditLog,
    Inventory,
    JobStatus,
    Order,
    OrderStatus,
    PriceHistory,
    Product,
    ScheduledJob,
)
from app.integrations.google_sheets import InMemorySheetsClient
from app.services.analytics_service import AnalyticsService
from app.services.order_service import OrderService, OrderValidationError
from app.services.sheets_sync import ProductCatalogService

router = APIRouter(prefix="/admin", tags=["admin"])

ROLE_RANK = {"viewer": 1, "owner": 2}


def _verify_admin(
    required_role: Literal["viewer", "owner"],
    x_admin_key: str | None,
    x_admin_role: str | None,
    settings: Settings,
) -> str:
    if not settings.admin_api_key or not x_admin_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or unconfigured admin API key.",
        )
    if not hmac.compare_digest(x_admin_key, settings.admin_api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin API key.",
        )
    role = (x_admin_role or "owner").strip().lower()
    if role not in ROLE_RANK or ROLE_RANK[role] < ROLE_RANK[required_role]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient role permissions.",
        )
    return role


def require_viewer(
    settings: Annotated[Settings, Depends(get_settings)],
    x_admin_key: Annotated[str | None, Header(alias="X-Admin-Key")] = None,
    x_admin_role: Annotated[str | None, Header(alias="X-Admin-Role")] = "owner",
) -> str:
    """Authorize viewer or owner role."""
    return _verify_admin("viewer", x_admin_key, x_admin_role, settings)


def require_owner(
    settings: Annotated[Settings, Depends(get_settings)],
    x_admin_key: Annotated[str | None, Header(alias="X-Admin-Key")] = None,
    x_admin_role: Annotated[str | None, Header(alias="X-Admin-Role")] = "owner",
) -> str:
    """Authorize owner-level mutations."""
    return _verify_admin("owner", x_admin_key, x_admin_role, settings)


class OrderStatusUpdateRequest(BaseModel):
    """Payload to update an order status."""

    status: OrderStatus
    reason: str = "Updated by admin"


class ProductUpdateRequest(BaseModel):
    """Payload to update product price, availability, or stock level."""

    price_bdt: int | None = Field(default=None, ge=1)
    is_available: bool | None = None
    quantity_on_hand: int | None = Field(default=None, ge=0)


@router.get("/orders")
async def list_orders(
    _role: Annotated[str, Depends(require_viewer)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    order_status: Annotated[OrderStatus | None, Query()] = None,
) -> list[dict[str, Any]]:
    """List orders for administrative review."""
    stmt = select(Order).order_by(Order.created_at.desc()).limit(100)
    if order_status is not None:
        stmt = stmt.where(Order.order_status == order_status)
    orders = (await session.execute(stmt)).scalars().all()
    return [
        {
            "order_id": o.order_id,
            "customer_name": o.customer_name,
            "phone": o.phone,
            "district": o.district,
            "upazila": o.upazila,
            "subtotal_bdt": o.subtotal_bdt,
            "delivery_charge": o.delivery_charge,
            "total_bdt": o.total_bdt,
            "payment_status": o.payment_status,
            "order_status": o.order_status,
            "created_at": o.created_at.isoformat(),
        }
        for o in orders
    ]


@router.patch("/orders/{order_id}/status")
async def update_order_status(
    order_id: str,
    body: OrderStatusUpdateRequest,
    request: Request,
    _role: Annotated[str, Depends(require_owner)],
) -> dict[str, Any]:
    """Transition an order status safely using OrderService rules."""
    catalog = ProductCatalogService(
        sheets_client=InMemorySheetsClient(),
        session_factory=request.app.state.session_factory,
    )
    order_service = OrderService(
        session_factory=request.app.state.session_factory,
        catalog_service=catalog,
    )
    try:
        if body.status == OrderStatus.CANCELLED:
            updated = await order_service.cancel_order(order_id=order_id, reason=body.reason)
        else:
            updated = await order_service.update_status(order_id=order_id, new_status=body.status)
    except OrderValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return {"order_id": updated.order_id, "order_status": updated.order_status}


@router.get("/products")
async def list_products(
    _role: Annotated[str, Depends(require_viewer)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    """List all catalog products with inventory levels."""
    rows = (
        await session.execute(
            select(Product, Inventory)
            .outerjoin(Inventory, Product.sku == Inventory.product_sku)
            .order_by(Product.sku.asc())
        )
    ).all()
    return [
        {
            "sku": prod.sku,
            "name": prod.name,
            "category": prod.category,
            "pack_size": prod.pack_size,
            "price_bdt": prod.price_bdt,
            "is_quotation_only": prod.is_quotation_only,
            "is_available": prod.is_available,
            "quantity_on_hand": inv.quantity_on_hand if inv else None,
            "reserved_quantity": inv.reserved_quantity if inv else None,
        }
        for prod, inv in rows
    ]


@router.patch("/products/{sku}")
async def update_product(
    sku: str,
    body: ProductUpdateRequest,
    _role: Annotated[str, Depends(require_owner)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Update product pricing (with PriceHistory), availability, or stock level."""
    normalized_sku = sku.strip().upper()
    product = (
        await session.execute(select(Product).where(Product.sku == normalized_sku))
    ).scalar_one_or_none()
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found.")

    if body.price_bdt is not None and body.price_bdt != product.price_bdt:
        session.add(
            PriceHistory(
                product_sku=product.sku,
                old_price_bdt=product.price_bdt,
                new_price_bdt=body.price_bdt,
                changed_by="admin_api",
            )
        )
        product.price_bdt = body.price_bdt

    if body.is_available is not None:
        product.is_available = body.is_available

    if body.quantity_on_hand is not None:
        inv = (
            await session.execute(
                select(Inventory).where(Inventory.product_sku == normalized_sku)
            )
        ).scalar_one_or_none()
        if inv is None:
            inv = Inventory(product_sku=normalized_sku, quantity_on_hand=body.quantity_on_hand)
            session.add(inv)
        else:
            if body.quantity_on_hand < inv.reserved_quantity:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="quantity_on_hand cannot be less than reserved_quantity.",
                )
            inv.quantity_on_hand = body.quantity_on_hand

    session.add(
        AuditLog(
            actor="admin_api",
            action="product_updated",
            entity_type="product",
            entity_id=normalized_sku,
        )
    )
    await session.commit()
    return {
        "sku": product.sku,
        "price_bdt": product.price_bdt,
        "is_available": product.is_available,
    }


@router.get("/reports/daily")
async def get_daily_report(
    _role: Annotated[str, Depends(require_viewer)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    report_date: Annotated[date | None, Query()] = None,
) -> dict[str, Any]:
    """Return daily sales, orders, and product breakdown metrics."""
    analytics = AnalyticsService()
    report = await analytics.generate_daily_report(session, target_date=report_date)
    return {
        **asdict(report),
        "telegram_summary": analytics.format_telegram_report(report),
    }


@router.get("/health/detailed")
async def detailed_health(
    request: Request,
    _role: Annotated[str, Depends(require_viewer)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Return detailed operational counters for monitoring."""
    failed_jobs = (
        await session.execute(
            select(func.count(ScheduledJob.id)).where(ScheduledJob.status == JobStatus.FAILED)
        )
    ).scalar_one()
    pending_jobs = (
        await session.execute(
            select(func.count(ScheduledJob.id)).where(
                ScheduledJob.status.in_([JobStatus.PENDING, JobStatus.RETRYING])
            )
        )
    ).scalar_one()
    return {
        "status": "ok",
        "redis_connected": getattr(request.app.state, "arq_pool", None) is not None,
        "failed_jobs": failed_jobs,
        "pending_jobs": pending_jobs,
    }
