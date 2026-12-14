"""Phase 2 tests for SQLAlchemy schema, Alembic, ARQ worker, retries, and backup."""

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import (
    Base,
    Inventory,
    Order,
    OrderStatus,
    Product,
    ScheduledJob,
)
from app.db.repository import AutomationRepository
from app.workers.event_worker import (
    enqueue_webhook_event,
    process_pending_jobs,
    process_webhook_event,
)
from scripts.backup_database import backup_sqlite_database
from scripts.init_database import init_database

EXPECTED_TABLES = {
    "customers",
    "customer_sessions",
    "processed_events",
    "products",
    "price_history",
    "inventory",
    "orders",
    "order_items",
    "payments",
    "deliveries",
    "message_logs",
    "consents",
    "scheduled_jobs",
    "scheduled_posts",
    "audit_logs",
}


@pytest.mark.asyncio
async def test_alembic_initializes_all_15_tables_and_persists_data(tmp_path: Path) -> None:
    db_path = tmp_path / "alembic_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    await asyncio.to_thread(init_database, database_url=db_url)

    engine = create_async_engine_from_url(db_url)
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
    assert EXPECTED_TABLES.issubset(table_names)

    session_factory = create_session_factory(engine)
    async with session_factory() as session:
        repo = AutomationRepository(session)
        customer = await repo.get_or_create_customer("psid-101", name="টেস্ট ক্রেতা")
        assert customer.id is not None
    await engine.dispose()

    # Reconnect after engine disposal to prove persistence
    engine2 = create_async_engine_from_url(db_url)
    session_factory2 = create_session_factory(engine2)
    async with session_factory2() as session2:
        repo2 = AutomationRepository(session2)
        loaded = await repo2.get_or_create_customer("psid-101")
        assert loaded.name == "টেস্ট ক্রেতা"
    await engine2.dispose()


@pytest.mark.asyncio
async def test_duplicate_events_and_oversell_constraints(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/constraints.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    async with session_factory() as session:
        repo = AutomationRepository(session)
        first = await repo.record_event_and_enqueue_job(
            event_id="msg:mid.999",
            payload_json='{"object":"page"}',
        )
        second = await repo.record_event_and_enqueue_job(
            event_id="msg:mid.999",
            payload_json='{"object":"page"}',
        )
        assert first is True
        assert second is False

        # Duplicate source_event_id cannot create duplicate orders
        customer = await repo.get_or_create_customer("psid-order-1")
        order1 = Order(
            order_id="ORD-0001",
            customer_id=customer.id,
            source_event_id="msg:mid.999",
            customer_name="আরিফ",
            phone="01700000000",
            district="Pabna",
            upazila="Ishwardi",
            full_address="Ishwardi Bazar",
            subtotal_bdt=360,
            delivery_charge=60,
            discount_bdt=0,
            total_bdt=420,
            order_status=OrderStatus.CONFIRMED,
            customer_confirmation=True,
        )
        session.add(order1)
        await session.commit()

        order2 = Order(
            order_id="ORD-0002",
            customer_id=customer.id,
            source_event_id="msg:mid.999",
            customer_name="আরিফ",
            phone="01700000000",
            district="Pabna",
            upazila="Ishwardi",
            full_address="Ishwardi Bazar",
            subtotal_bdt=360,
            delivery_charge=60,
            discount_bdt=0,
            total_bdt=420,
            order_status=OrderStatus.CONFIRMED,
            customer_confirmation=True,
        )
        session.add(order2)
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

        # Inventory constraint prevents overselling
        session.add(
            Product(
                sku="OIL-1L",
                name="Ghani Mustard Oil",
                category="Retail",
                pack_size="1 Liter",
                price_bdt=250,
            )
        )
        session.add(Inventory(product_sku="OIL-1L", quantity_on_hand=5, reserved_quantity=6))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

    await engine.dispose()


@pytest.mark.asyncio
async def test_worker_processes_jobs_and_retries_failed_jobs(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/worker.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    async with session_factory() as session:
        repo = AutomationRepository(session)
        await repo.record_event_and_enqueue_job(
            event_id="msg:ok-1",
            payload_json='{"object":"page"}',
            max_attempts=2,
        )
        await repo.record_event_and_enqueue_job(
            event_id="msg:fail-1",
            payload_json='{"object":"page"}',
            max_attempts=2,
        )

    # First pass: msg:ok-1 completes, msg:fail-1 fails once -> RETRYING
    async def flaky_handler(job: ScheduledJob) -> None:
        if job.job_key == "msg:fail-1":
            raise RuntimeError("Transient Meta API timeout")

    summary = await process_pending_jobs(
        session_factory,
        retry_delay_seconds=0,
        handler=flaky_handler,
    )
    assert summary["completed"] == 1
    assert summary["retrying"] == 1

    # Second pass: msg:fail-1 hits max_attempts=2 -> FAILED
    summary2 = await process_pending_jobs(
        session_factory,
        retry_delay_seconds=0,
        handler=flaky_handler,
    )
    assert summary2["failed"] == 1

    async with session_factory() as session:
        repo = AutomationRepository(session)
        failed = await repo.list_failed_jobs()
        assert len(failed) == 1
        assert failed[0].job_key == "msg:fail-1"
        assert await repo.reset_failed_job_for_retry("msg:fail-1") is True

    # Third pass: handler succeeds after manual reset
    outcome = await process_webhook_event(
        {"session_factory": session_factory, "retry_delay_seconds": 0},
        "msg:fail-1",
    )
    assert outcome == "completed"

    await engine.dispose()


@pytest.mark.asyncio
async def test_arq_enqueue_with_fakeredis() -> None:
    fake_redis: Any = fakeredis.aioredis.FakeRedis()

    async def fake_enqueue(func_name: str, event_id: str, _job_id: str) -> None:
        await fake_redis.rpush("arq:queue", f"{func_name}:{event_id}:{_job_id}")

    class MockArqPool:
        async def enqueue_job(self, func_name: str, event_id: str, _job_id: str) -> None:
            await fake_enqueue(func_name, event_id, _job_id)

    enqueued = await enqueue_webhook_event("msg:arq-1", arq_pool=MockArqPool())  # type: ignore[arg-type]
    assert enqueued is True
    raw_item = await fake_redis.lpop("arq:queue")
    assert raw_item == b"process_webhook_event:msg:arq-1:msg:arq-1"
    await fake_redis.aclose()


def test_sqlite_backup_and_retention(tmp_path: Path) -> None:
    source_db = tmp_path / "taqwa_masala.db"
    backup_dir = tmp_path / "backups"

    with sqlite3.connect(source_db) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO t (name) VALUES ('সরিষার তেল')")
        conn.commit()

    b1 = backup_sqlite_database(source_db, backup_dir, keep=2)
    b2 = backup_sqlite_database(source_db, backup_dir, keep=2)
    b3 = backup_sqlite_database(source_db, backup_dir, keep=2)

    assert b3.exists()
    remaining = list(backup_dir.glob("taqwa_masala_*.db"))
    assert len(remaining) == 2
    assert b1.exists() is False or b2.exists()

    with sqlite3.connect(b3) as bconn:
        row = bconn.execute("SELECT name FROM t").fetchone()
        assert row == ("সরিষার তেল",)
