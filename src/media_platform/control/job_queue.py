"""Transactional PostgreSQL 16 job queue with SKIP LOCKED leases and monotonic fencing tokens."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, literal, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session, sessionmaker

from media_platform.core.errors import SecurityViolationError
from media_platform.db.models.core import Job, JobStatus
from media_platform.db.session import session_scope


class LeasedJob(BaseModel):
    """Immutable snapshot returned to a worker when a job lease is granted."""

    model_config = ConfigDict(frozen=True)

    job_id: uuid.UUID
    workspace_id: uuid.UUID
    production_run_id: uuid.UUID
    job_type: str
    payload: dict[str, Any]
    fencing_token: int
    attempt_count: int
    lease_expires_at: datetime


class TaskQueuePort(Protocol):
    """Abstract queue port allowing PostgreSQL queue today and Redis/Dramatiq in Phase 10."""

    def enqueue_job(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        job_type: str,
        idempotency_key: str,
        payload: dict[str, Any],
        required_capabilities: Sequence[str] = (),
        max_attempts: int = 3,
    ) -> uuid.UUID: ...

    def claim_next_job(
        self,
        *,
        worker_id: uuid.UUID,
        worker_capabilities: Sequence[str],
        lease_seconds: int = 120,
    ) -> LeasedJob | None: ...

    def heartbeat_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
        lease_seconds: int = 120,
        checkpoint_state: dict[str, Any] | None = None,
    ) -> datetime: ...

    def complete_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
    ) -> None: ...

    def fail_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
        error_message: str,
        retryable: bool = True,
    ) -> JobStatus: ...

    def reclaim_expired_leases(self) -> int: ...


def build_claim_next_job_query(worker_capabilities: Sequence[str]) -> Select[tuple[Job]]:
    """Construct the atomic PostgreSQL FOR UPDATE SKIP LOCKED query matching worker capabilities."""
    normalized_caps = sorted(set(worker_capabilities))
    return (
        select(Job)
        .where(
            Job.status == JobStatus.PENDING.value,
            Job.required_capabilities.op("<@")(literal(normalized_caps, type_=JSONB)),
        )
        .order_by(Job.created_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )


class PostgresJobQueue:
    """PostgreSQL-backed transactional job queue enforcing monotonic fencing tokens."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def enqueue_job(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        job_type: str,
        idempotency_key: str,
        payload: dict[str, Any],
        required_capabilities: Sequence[str] = (),
        max_attempts: int = 3,
    ) -> uuid.UUID:
        with session_scope(self._session_factory) as session:
            existing = session.scalar(select(Job).where(Job.idempotency_key == idempotency_key))
            if existing is not None:
                return existing.id

            job = Job(
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                job_type=job_type,
                idempotency_key=idempotency_key,
                required_capabilities=sorted(set(required_capabilities)),
                payload=payload,
                status=JobStatus.PENDING.value,
                max_attempts=max_attempts,
            )
            session.add(job)
            session.flush()
            return job.id

    def claim_next_job(
        self,
        *,
        worker_id: uuid.UUID,
        worker_capabilities: Sequence[str],
        lease_seconds: int = 120,
    ) -> LeasedJob | None:
        now = datetime.now(UTC)
        lease_until = now + timedelta(seconds=lease_seconds)

        with session_scope(self._session_factory) as session:
            stmt = build_claim_next_job_query(worker_capabilities)
            job = session.scalar(stmt)
            if job is None:
                return None

            job.status = JobStatus.LEASED.value
            job.leased_by_worker_id = worker_id
            job.lease_expires_at = lease_until
            job.fencing_token += 1
            job.attempt_count += 1
            session.flush()

            return LeasedJob(
                job_id=job.id,
                workspace_id=job.workspace_id,
                production_run_id=job.production_run_id,
                job_type=job.job_type,
                payload=dict(job.payload),
                fencing_token=job.fencing_token,
                attempt_count=job.attempt_count,
                lease_expires_at=lease_until,
            )

    def _lock_and_verify_lease(
        self,
        session: Session,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
    ) -> Job:
        job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
        if job is None:
            msg = f"Job not found: {job_id}"
            raise LookupError(msg)

        if (
            job.leased_by_worker_id != worker_id
            or job.fencing_token != fencing_token
            or job.status not in {JobStatus.LEASED.value, JobStatus.RUNNING.value}
        ):
            msg = (
                f"Stale fencing token or lost lease for job {job_id}: "
                f"submitted_token={fencing_token}, current_token={job.fencing_token}"
            )
            raise SecurityViolationError(
                msg,
                context={
                    "job_id": str(job_id),
                    "worker_id": str(worker_id),
                    "submitted_token": fencing_token,
                    "current_token": job.fencing_token,
                },
            )
        return job

    def heartbeat_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
        lease_seconds: int = 120,
        checkpoint_state: dict[str, Any] | None = None,
    ) -> datetime:
        new_expiry = datetime.now(UTC) + timedelta(seconds=lease_seconds)
        with session_scope(self._session_factory) as session:
            job = self._lock_and_verify_lease(
                session, job_id=job_id, worker_id=worker_id, fencing_token=fencing_token
            )
            job.status = JobStatus.RUNNING.value
            job.lease_expires_at = new_expiry
            if checkpoint_state is not None:
                job.checkpoint_state = checkpoint_state
            return new_expiry

    def complete_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
    ) -> None:
        with session_scope(self._session_factory) as session:
            job = self._lock_and_verify_lease(
                session, job_id=job_id, worker_id=worker_id, fencing_token=fencing_token
            )
            job.status = JobStatus.SUCCEEDED.value
            job.completed_at = datetime.now(UTC)
            job.lease_expires_at = None

    def fail_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
        error_message: str,
        retryable: bool = True,
    ) -> JobStatus:
        with session_scope(self._session_factory) as session:
            job = self._lock_and_verify_lease(
                session, job_id=job_id, worker_id=worker_id, fencing_token=fencing_token
            )
            job.last_error = error_message[:4000]
            job.leased_by_worker_id = None
            job.lease_expires_at = None

            if retryable and job.attempt_count < job.max_attempts:
                job.status = JobStatus.PENDING.value
                return JobStatus.PENDING

            job.status = JobStatus.QUARANTINED_DEAD_LETTER.value
            return JobStatus.QUARANTINED_DEAD_LETTER

    def reclaim_expired_leases(self) -> int:
        """Return expired leases to PENDING or quarantine jobs that exhausted max_attempts."""
        now = datetime.now(UTC)
        reclaimed = 0
        with session_scope(self._session_factory) as session:
            stmt = (
                select(Job)
                .where(
                    Job.status.in_([JobStatus.LEASED.value, JobStatus.RUNNING.value]),
                    Job.lease_expires_at.is_not(None),
                    Job.lease_expires_at < now,
                )
                .with_for_update(skip_locked=True)
            )
            for job in session.scalars(stmt):
                job.leased_by_worker_id = None
                job.lease_expires_at = None
                job.last_error = "Lease expired without worker heartbeat."
                if job.attempt_count >= job.max_attempts:
                    job.status = JobStatus.QUARANTINED_DEAD_LETTER.value
                else:
                    job.status = JobStatus.PENDING.value
                reclaimed += 1
        return reclaimed
