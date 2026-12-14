"""Repository functions for durable event persistence, job retries, and CRM entities."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AuditLog,
    Customer,
    CustomerSession,
    JobStatus,
    ProcessedEvent,
    ScheduledJob,
    SessionStatus,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class AutomationRepository:
    """Data-access layer encapsulating Phase 2 persistence and idempotency."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def is_event_processed(self, event_id: str) -> bool:
        """Return True if event_id already exists in processed_events."""
        stmt = select(ProcessedEvent.id).where(ProcessedEvent.event_id == event_id)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def record_event_and_enqueue_job(
        self,
        *,
        event_id: str,
        payload_json: str,
        source: str = "meta_webhook",
        object_type: str | None = None,
        job_type: str = "webhook_event",
        max_attempts: int = 5,
    ) -> bool:
        """Atomically persist an incoming webhook event and enqueue its background job.

        Returns True when the event is new and queued, or False if it is a duplicate.
        """
        try:
            async with self._session.begin_nested():
                self._session.add(
                    ProcessedEvent(
                        event_id=event_id,
                        source=source,
                        object_type=object_type,
                        payload_json=payload_json,
                    )
                )
                self._session.add(
                    ScheduledJob(
                        job_key=event_id,
                        job_type=job_type,
                        payload_json=payload_json,
                        status=JobStatus.PENDING,
                        max_attempts=max_attempts,
                    )
                )
                self._session.add(
                    AuditLog(
                        actor="webhook_gateway",
                        action="event_accepted",
                        entity_type="processed_event",
                        entity_id=event_id,
                    )
                )
        except IntegrityError:
            return False

        await self._session.commit()
        return True

    async def get_job_by_key(self, job_key: str) -> ScheduledJob | None:
        """Fetch a scheduled job by its unique job_key."""
        stmt = select(ScheduledJob).where(ScheduledJob.job_key == job_key)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def mark_job_processing(self, job_key: str) -> ScheduledJob | None:
        """Transition job to PROCESSING and increment attempt counter."""
        job = await self.get_job_by_key(job_key)
        if job is None:
            return None
        job.status = JobStatus.PROCESSING
        job.attempts += 1
        job.updated_at = _utcnow()
        await self._session.commit()
        return job

    async def mark_job_completed(self, job_key: str) -> None:
        """Mark a job COMPLETED and record an audit log."""
        job = await self.get_job_by_key(job_key)
        if job is None:
            return
        job.status = JobStatus.COMPLETED
        job.last_error = None
        job.updated_at = _utcnow()
        self._session.add(
            AuditLog(
                actor="event_worker",
                action="job_completed",
                entity_type="scheduled_job",
                entity_id=job_key,
            )
        )
        await self._session.commit()

    async def mark_job_retry_or_failed(
        self,
        job_key: str,
        error_message: str,
        *,
        retry_delay_seconds: int = 10,
    ) -> JobStatus:
        """Schedule retry if attempts < max_attempts, otherwise mark FAILED."""
        job = await self.get_job_by_key(job_key)
        if job is None:
            return JobStatus.FAILED

        now = _utcnow()
        job.last_error = error_message[:2000]
        job.updated_at = now

        if job.attempts < job.max_attempts:
            backoff_seconds = retry_delay_seconds * (2 ** max(job.attempts - 1, 0))
            job.status = JobStatus.RETRYING
            job.next_run_at = now + timedelta(seconds=backoff_seconds)
            final_status = JobStatus.RETRYING
        else:
            job.status = JobStatus.FAILED
            final_status = JobStatus.FAILED

        self._session.add(
            AuditLog(
                actor="event_worker",
                action=f"job_{final_status.lower()}",
                entity_type="scheduled_job",
                entity_id=job_key,
                details_json=error_message[:500],
            )
        )
        await self._session.commit()
        return final_status

    async def list_pending_or_retryable_jobs(self, limit: int = 50) -> list[ScheduledJob]:
        """Return jobs ready to run or retry."""
        now = _utcnow()
        stmt = (
            select(ScheduledJob)
            .where(
                ScheduledJob.status.in_([JobStatus.PENDING, JobStatus.RETRYING]),
                ScheduledJob.next_run_at <= now,
            )
            .order_by(ScheduledJob.created_at.asc())
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_failed_jobs(self, limit: int = 50) -> list[ScheduledJob]:
        """Return permanently failed jobs eligible for manual re-queue."""
        stmt = (
            select(ScheduledJob)
            .where(ScheduledJob.status == JobStatus.FAILED)
            .order_by(ScheduledJob.updated_at.desc())
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def reset_failed_job_for_retry(self, job_key: str) -> bool:
        """Reset a FAILED job back to PENDING so the worker can retry it."""
        job = await self.get_job_by_key(job_key)
        if job is None or job.status != JobStatus.FAILED:
            return False
        job.status = JobStatus.PENDING
        job.attempts = 0
        job.next_run_at = _utcnow()
        job.last_error = None
        job.updated_at = _utcnow()
        self._session.add(
            AuditLog(
                actor="admin_retry",
                action="job_requeued",
                entity_type="scheduled_job",
                entity_id=job_key,
            )
        )
        await self._session.commit()
        return True

    async def get_or_create_customer(self, psid: str, name: str | None = None) -> Customer:
        """Return existing customer for PSID or create a new record."""
        stmt = select(Customer).where(Customer.psid == psid)
        result = await self._session.execute(stmt)
        customer = result.scalar_one_or_none()
        if customer is not None:
            return customer

        customer = Customer(psid=psid, name=name)
        self._session.add(customer)
        await self._session.commit()
        await self._session.refresh(customer)
        return customer

    async def get_or_create_session(self, customer: Customer) -> CustomerSession:
        """Return existing conversation session for customer or create a NEW one."""
        assert customer.psid is not None
        stmt = select(CustomerSession).where(CustomerSession.psid == customer.psid)
        result = await self._session.execute(stmt)
        session_obj = result.scalar_one_or_none()
        if session_obj is not None:
            return session_obj

        session_obj = CustomerSession(
            customer_id=customer.id,
            psid=customer.psid,
            status=SessionStatus.NEW,
        )
        self._session.add(session_obj)
        await self._session.commit()
        await self._session.refresh(session_obj)
        return session_obj

    async def add_audit_log(
        self,
        *,
        actor: str,
        action: str,
        entity_type: str,
        entity_id: str,
        details_json: str | None = None,
    ) -> AuditLog:
        """Persist an audit log entry."""
        entry = AuditLog(
            actor=actor,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details_json=details_json,
        )
        self._session.add(entry)
        await self._session.commit()
        return entry
