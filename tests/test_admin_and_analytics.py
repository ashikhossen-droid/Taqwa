"""Phase 8 tests for admin auth, role permissions, order/product APIs, and daily analytics."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _make_admin_settings(db_path: Path) -> Settings:
    return Settings(
        app_env="test",
        meta_page_id="248750388325614",
        meta_verify_token="verify-secret",
        meta_app_secret="app-secret",
        admin_api_key="strong-owner-admin-key",
        database_url=f"sqlite+aiosqlite:///{db_path}",
        queue_backend="sqlite",
    )


def test_admin_auth_rbac_product_order_management_and_daily_report(tmp_path: Path) -> None:
    db_path = tmp_path / "admin.db"
    settings = _make_admin_settings(db_path)

    with TestClient(create_app(settings=settings)) as client:
        # 1. Missing or wrong admin key fails closed with 401
        assert client.get("/admin/orders").status_code == 401
        assert (
            client.get("/admin/orders", headers={"X-Admin-Key": "wrong"}).status_code == 401
        )

        viewer_headers = {"X-Admin-Key": "strong-owner-admin-key", "X-Admin-Role": "viewer"}
        owner_headers = {"X-Admin-Key": "strong-owner-admin-key", "X-Admin-Role": "owner"}

        # 2. Seed product, inventory, and orders directly via app DB for verification
        import asyncio

        from app.db.models import Customer, Inventory, Order, OrderItem, OrderStatus, Product

        async def _seed_state() -> None:
            async with client.app.state.session_factory() as session:
                session.add(
                    Product(
                        sku="OIL-1L",
                        name="Ghani Mustard Oil",
                        category="Retail",
                        pack_size="1 Liter",
                        price_bdt=240,
                    )
                )
                await session.flush()
                session.add(
                    Inventory(product_sku="OIL-1L", quantity_on_hand=20, reserved_quantity=2)
                )
                cust = Customer(psid="psid-admin-1", name="তারেক")
                session.add(cust)
                await session.flush()

                session.add_all(
                    [
                        Order(
                            order_id="TMB-ADM1",
                            customer_id=cust.id,
                            customer_name="তারেক",
                            phone="01711111111",
                            district="Pabna",
                            upazila="Ishwardi",
                            full_address="Ishwardi",
                            subtotal_bdt=480,
                            delivery_charge=60,
                            discount_bdt=0,
                            total_bdt=540,
                            payment_method="COD",
                            payment_status="UNPAID",
                            order_status=OrderStatus.CONFIRMED,
                            customer_confirmation=True,
                        ),
                        Order(
                            order_id="TMB-ADM2",
                            customer_id=cust.id,
                            customer_name="তারেক",
                            phone="01711111111",
                            district="Pabna",
                            upazila="Ishwardi",
                            full_address="Ishwardi",
                            subtotal_bdt=240,
                            delivery_charge=60,
                            discount_bdt=0,
                            total_bdt=300,
                            payment_method="COD",
                            payment_status="UNPAID",
                            order_status=OrderStatus.CANCELLED,
                            customer_confirmation=True,
                        ),
                    ]
                )
                await session.flush()
                session.add(
                    OrderItem(
                        order_id="TMB-ADM1",
                        product_sku="OIL-1L",
                        product_name="Ghani Mustard Oil (1 Liter)",
                        quantity=2,
                        unit_price=240,
                        line_total=480,
                    )
                )
                await session.commit()

        asyncio.run(_seed_state())

        # 3. Viewer can inspect orders, products, and daily report
        orders_resp = client.get("/admin/orders", headers=viewer_headers)
        assert orders_resp.status_code == 200
        assert len(orders_resp.json()) == 2

        products_resp = client.get("/admin/products", headers=viewer_headers)
        assert products_resp.status_code == 200
        assert products_resp.json()[0]["sku"] == "OIL-1L"

        # 4. Viewer CANNOT mutate product or order status (403 Forbidden)
        forbidden_patch = client.patch(
            "/admin/products/OIL-1L",
            json={"price_bdt": 260},
            headers=viewer_headers,
        )
        assert forbidden_patch.status_code == 403

        # 5. Owner can update product price & order status
        price_patch = client.patch(
            "/admin/products/OIL-1L",
            json={"price_bdt": 260, "quantity_on_hand": 25},
            headers=owner_headers,
        )
        assert price_patch.status_code == 200
        assert price_patch.json()["price_bdt"] == 260

        status_patch = client.patch(
            "/admin/orders/TMB-ADM1/status",
            json={"status": "PROCESSING"},
            headers=owner_headers,
        )
        assert status_patch.status_code == 200
        assert status_patch.json()["order_status"] == "PROCESSING"

        # 6. Daily report reflects active non-cancelled sales accurately
        report_resp = client.get("/admin/reports/daily", headers=viewer_headers)
        assert report_resp.status_code == 200
        report = report_resp.json()
        assert report["total_orders"] == 2
        assert report["confirmed_orders"] == 1
        assert report["cancelled_orders"] == 1
        assert report["gross_sales_bdt"] == 540
        assert report["pending_payments_bdt"] == 540
        assert report["product_wise_sales"]["OIL-1L"] == {"quantity": 2, "revenue_bdt": 480}

        # 7. Detailed operational health check works
        health_resp = client.get("/admin/health/detailed", headers=viewer_headers)
        assert health_resp.status_code == 200
        assert health_resp.json()["status"] == "ok"
