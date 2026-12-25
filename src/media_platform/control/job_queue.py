"""Transactional PostgreSQL 16 job queue with DB-clock leases, fencing tokens, and Unit-of-Work API.

Canonical lock acquisition order (enforced across all methods to prevent AB-BA deadlocks):
    1. Worker row (FOR UPDATE when mutating last_heartbeat_at, FOR SHARE when read-only)
    2. Job row (FOR UPDATE / FOR UPDATE SKIP LOCKED)
"""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Select, func, literal, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import bind_log_context, get_logger, redact_text
from media_platform.db.models.core import Job, JobStatus, Worker, WorkerStatus
from media_platform.db.session import session_scope
from media_platform.ports.queue import HeartbeatResult, LeasedJob, TaskQueuePort

logger = get_logger(__name__)

MIN_LEASE_SECONDS = 5
MAX_BACKOFF_SECONDS = 300

__all__ = [
    "MAX_BACKOFF_SECONDS",
    "MIN_LEASE_SECONDS",
    "HeartbeatResult",
    "LeasedJob",
    "PostgresJobQueue",
    "TaskQueuePort",
    "build_claim_next_job_query",
]


def _get_db_clock(session: Session) -> datetime:
    """Fetch live PostgreSQL wall-clock timestamp (clock_timestamp) for lease expiry accuracy."""
    now = session.scalar(select(func.clock_timestamp()))
    if not isinstance(now, datetime):
        msg = "PostgreSQL did not return a valid datetime for clock_timestamp()."
        raise RuntimeError(msg)
    return now


def _validate_lease_seconds(lease_seconds: int) -> None:
    if lease_seconds < MIN_LEASE_SECONDS:
        msg = f"lease_seconds must be >= {MIN_LEASE_SECONDS}, got {lease_seconds}."
        raise ValueError(msg)


def _canonical_json_hash(data: Any) -> str:
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _compute_jittered_backoff(base_backoff_seconds: int, attempt_count: int) -> float:
    """Compute exponential backoff with +-20% CSPRNG jitter to prevent thundering herds."""
    if base_backoff_seconds <= 0:
        return 0.0
    exponent = min(30, max(0, attempt_count - 1))
    raw = min(MAX_BACKOFF_SECONDS, base_backoff_seconds * (1 << exponent))
    jitter_factor = (80 + secrets.randbelow(41)) / 100.0
    return min(float(MAX_BACKOFF_SECONDS), float(raw) * jitter_factor)


def build_claim_next_job_query(worker_capabilities: Sequence[str]) -> Select[Any]:
    """Build atomic PostgreSQL FOR UPDATE SKIP LOCKED query enforcing backoff and capabilities."""
    normalized_caps = sorted(set(worker_capabilities))
    return (
        select(Job)
        .where(
            Job.status == JobStatus.PENDING.value,
            Job.available_at <= func.clock_timestamp(),
            Job.cancelled_at.is_(None),
            Job.required_capabilities.op("<@")(literal(normalized_caps, type_=JSONB)),
        )
        .order_by(Job.priority.desc(), Job.available_at.asc(), Job.created_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )


class PostgresJobQueue:
    """PostgreSQL-backed transactional job queue enforcing DB-clock leases and fencing tokens."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def _lock_worker_in_session(
        self,
        session: Session,
        *,
        worker_id: uuid.UUID,
        for_update: bool,
    ) -> Worker:
        """Lock Worker row BEFORE any Job row using exact final lock strength (prevents upgrades)."""
        stmt = select(Worker).where(Worker.id == worker_id)
        stmt = stmt.with_for_update() if for_update else stmt.with_for_update(read=True)
        worker = session.scalar(stmt)
        if worker is None:
            msg = f"Unregistered worker cannot access jobs: {worker_id}"
            raise SecurityViolationError(msg, context={"worker_id": str(worker_id)})
        return worker

    def enqueue_job_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        job_type: str,
        idempotency_key: str,
        payload: dict[str, Any],
        required_capabilities: Sequence[str] = (),
        max_attempts: int = 3,
        priority: int = 0,
    ) -> uuid.UUID:
        """Atomically enqueue a job scoped to (workspace_id, job_type, idempotency_key)."""
        job_id = uuid.uuid4()
        normalized_caps = sorted(set(required_capabilities))
        insert_stmt = (
            pg_insert(Job)
            .values(
                id=job_id,
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                job_type=job_type,
                idempotency_key=idempotency_key,
                required_capabilities=normalized_caps,
                payload=payload,
                status=JobStatus.PENDING.value,
                priority=priority,
                max_attempts=max_attempts,
            )
            .on_conflict_do_nothing(
                index_elements=["workspace_id", "job_type", "idempotency_key"],
            )
            .returning(Job.id)
        )
        inserted_id = session.scalar(insert_stmt)
        if inserted_id is not None:
            with bind_log_context(
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                job_id=inserted_id,
            ):
                logger.info(
                    "job_enqueued",
                    job_type=job_type,
                    priority=priority,
                    required_capabilities=normalized_caps,
                )
            return inserted_id

        existing = session.scalar(
            select(Job).where(
                Job.workspace_id == workspace_id,
                Job.job_type == job_type,
                Job.idempotency_key == idempotency_key,
            )
        )
        if existing is None:
            msg = "Concurrent idempotent enqueue conflict could not be resolved."
            raise ValidationGateError(msg, context={"idempotency_key": idempotency_key})

        if existing.production_run_id != production_run_id:
            msg = (
                f"Idempotency key '{idempotency_key}' for job_type '{job_type}' is already "
                f"bound to a different production_run_id ({existing.production_run_id})."
            )
            raise ValidationGateError(
                msg,
                context={
                    "workspace_id": str(workspace_id),
                    "existing_run_id": str(existing.production_run_id),
                    "requested_run_id": str(production_run_id),
                },
            )

        if _canonical_json_hash(existing.payload) != _canonical_json_hash(payload) or sorted(
            set(existing.required_capabilities)
        ) != normalized_caps:
            msg = (
                f"Idempotency key '{idempotency_key}' for job_type '{job_type}' was already "
                "enqueued with different payload or required_capabilities."
            )
            raise ValidationGateError(
                msg,
                context={"workspace_id": str(workspace_id), "idempotency_key": idempotency_key},
            )
        return existing.id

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
        priority: int = 0,
    ) -> uuid.UUID:
        with session_scope(self._session_factory) as session:
            return self.enqueue_job_in_session(
                session,
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                job_type=job_type,
                idempotency_key=idempotency_key,
                payload=payload,
                required_capabilities=required_capabilities,
                max_attempts=max_attempts,
                priority=priority,
            )

    def claim_next_job_in_session(
        self,
        session: Session,
        *,
        worker_id: uuid.UUID,
        worker_capabilities: Sequence[str] | None = None,
        lease_seconds: int = 120,
    ) -> LeasedJob | None:
        """Claim the highest-priority eligible job for an ONLINE worker using DB clock."""
        _validate_lease_seconds(lease_seconds)

        # Lock Worker FOR UPDATE up front because claiming updates worker.last_heartbeat_at.
        worker = self._lock_worker_in_session(session, worker_id=worker_id, for_update=True)
        if worker.status == WorkerStatus.QUARANTINED.value:
            msg = f"Quarantined worker cannot claim jobs: {worker_id}"
            raise SecurityViolationError(msg, context={"worker_id": str(worker_id)})
        if worker.status != WorkerStatus.ONLINE.value:
            return None

        registered_caps = set(worker.capabilities)
        if worker_capabilities is None:
            effective_caps = sorted(registered_caps)
        else:
            effective_caps = sorted(registered_caps.intersection(worker_capabilities))

        stmt = build_claim_next_job_query(effective_caps)
        claimed_job: Job | None = session.scalar(stmt)
        if claimed_job is None:
            return None

        db_now = _get_db_clock(session)
        lease_until = db_now + timedelta(seconds=lease_seconds)

        claimed_job.status = JobStatus.LEASED.value
        claimed_job.leased_by_worker_id = worker_id
        claimed_job.lease_expires_at = lease_until
        claimed_job.fencing_token += 1
        claimed_job.attempt_count += 1
        worker.last_heartbeat_at = db_now
        session.flush()

        with bind_log_context(
            workspace_id=claimed_job.workspace_id,
            production_run_id=claimed_job.production_run_id,
            job_id=claimed_job.id,
            worker_id=worker_id,
            fencing_token=claimed_job.fencing_token,
        ):
            logger.info(
                "job_claimed",
                job_type=claimed_job.job_type,
                attempt_count=claimed_job.attempt_count,
                lease_seconds=lease_seconds,
            )

        return LeasedJob(
            job_id=claimed_job.id,
            workspace_id=claimed_job.workspace_id,
            production_run_id=claimed_job.production_run_id,
            job_type=claimed_job.job_type,
            payload=dict(claimed_job.payload),
            fencing_token=claimed_job.fencing_token,
            attempt_count=claimed_job.attempt_count,
            lease_expires_at=lease_until,
        )

    def claim_next_job(
        self,
        *,
        worker_id: uuid.UUID,
        worker_capabilities: Sequence[str] | None = None,
        lease_seconds: int = 120,
    ) -> LeasedJob | None:
        with session_scope(self._session_factory) as session:
            return self.claim_next_job_in_session(
                session,
                worker_id=worker_id,
                worker_capabilities=worker_capabilities,
                lease_seconds=lease_seconds,
            )

    def verify_active_lease_in_session(
        self,
        session: Session,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
        lock_worker_for_update: bool = False,
    ) -> tuple[Job, datetime]:
        """Lock Worker FIRST, then Job (FOR UPDATE), and verify active ownership via DB clock."""
        worker = self._lock_worker_in_session(
            session,
            worker_id=worker_id,
            for_update=lock_worker_for_update,
        )
        if worker.status in {
            WorkerStatus.QUARANTINED.value,
            WorkerStatus.OFFLINE.value,
        }:
            msg = f"Worker {worker_id} is revoked or offline and cannot mutate job {job_id}."
            raise SecurityViolationError(
                msg,
                context={"job_id": str(job_id), "worker_id": str(worker_id)},
            )

        job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
        if job is None:
            msg = f"Job not found: {job_id}"
            raise LookupError(msg)

        db_now = _get_db_clock(session)
        lease_expired = job.lease_expires_at is None or job.lease_expires_at <= db_now

        if (
            job.leased_by_worker_id != worker_id
            or job.fencing_token != fencing_token
            or job.status not in {JobStatus.LEASED.value, JobStatus.RUNNING.value}
            or lease_expired
        ):
            reason = "expired lease" if lease_expired else "stale fencing token or lost lease"
            msg = (
                f"Rejected job mutation ({reason}) for job {job_id}: "
                f"submitted_token={fencing_token}, current_token={job.fencing_token}"
            )
            raise SecurityViolationError(
                msg,
                context={
                    "job_id": str(job_id),
                    "worker_id": str(worker_id),
                    "submitted_token": fencing_token,
                    "current_token": job.fencing_token,
                    "lease_expired": lease_expired,
                },
            )
        return job, db_now

    def heartbeat_job_in_session(
        self,
        session: Session,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
        lease_seconds: int = 120,
        checkpoint_state: dict[str, Any] | None = None,
    ) -> HeartbeatResult:
        _validate_lease_seconds(lease_seconds)
        job, db_now = self.verify_active_lease_in_session(
            session,
            job_id=job_id,
            worker_id=worker_id,
            fencing_token=fencing_token,
            lock_worker_for_update=True,
        )

        worker = session.get(Worker, worker_id)
        if worker is not None:
            worker.last_heartbeat_at = db_now

        if job.cancelled_at is not None:
            job.status = JobStatus.CANCELLED.value
            job.lease_expires_at = None
            job.completed_at = db_now
            session.flush()
            with bind_log_context(
                workspace_id=job.workspace_id,
                production_run_id=job.production_run_id,
                job_id=job.id,
                worker_id=worker_id,
                fencing_token=fencing_token,
            ):
                logger.info("job_heartbeat_cancelled")
            return HeartbeatResult(lease_expires_at=db_now, should_cancel=True)

        new_expiry = db_now + timedelta(seconds=lease_seconds)
        job.status = JobStatus.RUNNING.value
        job.lease_expires_at = new_expiry
        if checkpoint_state is not None:
            job.checkpoint_state = checkpoint_state
        session.flush()
        with bind_log_context(
            workspace_id=job.workspace_id,
            production_run_id=job.production_run_id,
            job_id=job.id,
            worker_id=worker_id,
            fencing_token=fencing_token,
        ):
            logger.debug("job_heartbeat", lease_seconds=lease_seconds)
        return HeartbeatResult(lease_expires_at=new_expiry, should_cancel=False)

    def heartbeat_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
        lease_seconds: int = 120,
        checkpoint_state: dict[str, Any] | None = None,
    ) -> HeartbeatResult:
        with session_scope(self._session_factory) as session:
            return self.heartbeat_job_in_session(
                session,
                job_id=job_id,
                worker_id=worker_id,
                fencing_token=fencing_token,
                lease_seconds=lease_seconds,
                checkpoint_state=checkpoint_state,
            )

    def finalize_cancellation_after_rollback(self, job_id: uuid.UUID) -> None:
        """Persist CANCELLED status in a fresh transaction AFTER caller lock is released."""
        with session_scope(self._session_factory) as cancel_session:
            target = cancel_session.scalar(select(Job).where(Job.id == job_id).with_for_update())
            if (
                target is not None
                and target.cancelled_at is not None
                and target.status
                not in {
                    JobStatus.SUCCEEDED.value,
                    JobStatus.QUARANTINED_DEAD_LETTER.value,
                    JobStatus.CANCELLED.value,
                }
            ):
                now = _get_db_clock(cancel_session)
                target.status = JobStatus.CANCELLED.value
                target.lease_expires_at = None
                target.completed_at = now

    def complete_job_in_session(
        self,
        session: Session,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
    ) -> None:
        """Mark job SUCCEEDED inside caller's Unit-of-Work transaction (idempotent on retry).

        Acquires Worker (FOR SHARE) BEFORE Job (FOR UPDATE) to preserve global lock ordering.
        Never opens nested DB connections while holding locks; callers handling cancellation
        rollback cleanly and release locks before calling `finalize_cancellation_after_rollback`.
        """
        worker = self._lock_worker_in_session(session, worker_id=worker_id, for_update=False)
        if worker.status in {
            WorkerStatus.QUARANTINED.value,
            WorkerStatus.OFFLINE.value,
        }:
            msg = f"Worker {worker_id} is revoked or offline and cannot complete job {job_id}."
            raise SecurityViolationError(
                msg,
                context={"job_id": str(job_id), "worker_id": str(worker_id)},
            )

        job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
        if job is None:
            msg = f"Job not found: {job_id}"
            raise LookupError(msg)

        if (
            job.status == JobStatus.SUCCEEDED.value
            and job.leased_by_worker_id == worker_id
            and job.fencing_token == fencing_token
        ):
            return

        db_now = _get_db_clock(session)
        lease_expired = job.lease_expires_at is None or job.lease_expires_at <= db_now
        if (
            job.leased_by_worker_id != worker_id
            or job.fencing_token != fencing_token
            or job.status not in {JobStatus.LEASED.value, JobStatus.RUNNING.value}
            or lease_expired
        ):
            reason = "expired lease" if lease_expired else "stale fencing token or lost lease"
            msg = (
                f"Rejected job completion ({reason}) for job {job_id}: "
                f"submitted_token={fencing_token}, current_token={job.fencing_token}"
            )
            raise SecurityViolationError(
                msg,
                context={
                    "job_id": str(job_id),
                    "worker_id": str(worker_id),
                    "submitted_token": fencing_token,
                    "current_token": job.fencing_token,
                    "lease_expired": lease_expired,
                },
            )

        if job.cancelled_at is not None:
            msg = f"Cannot complete job {job_id}: job was cancelled by operator."
            raise SecurityViolationError(
                msg,
                context={"job_id": str(job_id), "cancelled": True},
            )

        job.status = JobStatus.SUCCEEDED.value
        job.completed_at = db_now
        job.lease_expires_at = None
        session.flush()

        with bind_log_context(
            workspace_id=job.workspace_id,
            production_run_id=job.production_run_id,
            job_id=job.id,
            worker_id=worker_id,
            fencing_token=fencing_token,
        ):
            logger.info("job_completed", job_type=job.job_type, attempt_count=job.attempt_count)

    def complete_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
    ) -> None:
        try:
            with session_scope(self._session_factory) as session:
                self.complete_job_in_session(
                    session,
                    job_id=job_id,
                    worker_id=worker_id,
                    fencing_token=fencing_token,
                )
        except SecurityViolationError as exc:
            if exc.context.get("cancelled") is True:
                # Outer transaction has rolled back and released the Job row lock.
                self.finalize_cancellation_after_rollback(job_id)
            raise

    def fail_job_in_session(
        self,
        session: Session,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
        error_message: str,
        retryable: bool = True,
        base_backoff_seconds: int = 15,
    ) -> JobStatus:
        job, db_now = self.verify_active_lease_in_session(
            session,
            job_id=job_id,
            worker_id=worker_id,
            fencing_token=fencing_token,
        )
        sanitized_error = redact_text(error_message)
        job.last_error = sanitized_error[:4000]
        job.leased_by_worker_id = None
        job.lease_expires_at = None

        if job.cancelled_at is not None:
            job.status = JobStatus.CANCELLED.value
            job.completed_at = db_now
            session.flush()
            next_status = JobStatus.CANCELLED
            delay_sec = 0.0
        elif retryable and job.attempt_count < job.max_attempts:
            delay_sec = _compute_jittered_backoff(base_backoff_seconds, job.attempt_count)
            job.status = JobStatus.PENDING.value
            job.available_at = db_now + timedelta(seconds=delay_sec)
            session.flush()
            next_status = JobStatus.PENDING
        else:
            delay_sec = 0.0
            job.status = JobStatus.QUARANTINED_DEAD_LETTER.value
            job.completed_at = db_now
            session.flush()
            next_status = JobStatus.QUARANTINED_DEAD_LETTER

        with bind_log_context(
            workspace_id=job.workspace_id,
            production_run_id=job.production_run_id,
            job_id=job.id,
            worker_id=worker_id,
            fencing_token=fencing_token,
        ):
            logger.warning(
                "job_failed",
                job_type=job.job_type,
                next_status=next_status.value,
                retryable=retryable,
                attempt_count=job.attempt_count,
                backoff_seconds=round(delay_sec, 2),
                error=sanitized_error[:500],
            )
        return next_status

    def fail_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        fencing_token: int,
        error_message: str,
        retryable: bool = True,
        base_backoff_seconds: int = 15,
    ) -> JobStatus:
        with session_scope(self._session_factory) as session:
            return self.fail_job_in_session(
                session,
                job_id=job_id,
                worker_id=worker_id,
                fencing_token=fencing_token,
                error_message=error_message,
                retryable=retryable,
                base_backoff_seconds=base_backoff_seconds,
            )

    def cancel_job_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        job_id: uuid.UUID,
        reason: str = "Cancelled by operator",
    ) -> bool:
        """Cancel a PENDING job immediately, or flag a LEASED/RUNNING job for abort."""
        job = session.scalar(
            select(Job)
            .where(Job.workspace_id == workspace_id, Job.id == job_id)
            .with_for_update()
        )
        if job is None:
            return False

        terminal = {
            JobStatus.SUCCEEDED.value,
            JobStatus.QUARANTINED_DEAD_LETTER.value,
            JobStatus.CANCELLED.value,
        }
        if job.status in terminal:
            return False

        db_now = _get_db_clock(session)
        sanitized_reason = redact_text(reason)
        job.cancelled_at = db_now
        job.last_error = sanitized_reason[:4000]
        if job.status == JobStatus.PENDING.value:
            job.status = JobStatus.CANCELLED.value
            job.completed_at = db_now
        session.flush()

        with bind_log_context(
            workspace_id=workspace_id,
            production_run_id=job.production_run_id,
            job_id=job.id,
        ):
            logger.info("job_cancelled", status=job.status, reason=sanitized_reason[:300])
        return True

    def cancel_job(
        self,
        *,
        workspace_id: uuid.UUID,
        job_id: uuid.UUID,
        reason: str = "Cancelled by operator",
    ) -> bool:
        with session_scope(self._session_factory) as session:
            return self.cancel_job_in_session(
                session,
                workspace_id=workspace_id,
                job_id=job_id,
                reason=reason,
            )

    def reclaim_expired_leases_in_session(self, session: Session) -> int:
        """Reclaim expired leases using live PostgreSQL clock_timestamp()."""
        db_now = _get_db_clock(session)
        reclaimed = 0
        stmt = (
            select(Job)
            .where(
                Job.status.in_([JobStatus.LEASED.value, JobStatus.RUNNING.value]),
                Job.lease_expires_at.is_not(None),
                Job.lease_expires_at < func.clock_timestamp(),
            )
            .with_for_update(skip_locked=True)
        )
        for job in session.scalars(stmt):
            job.leased_by_worker_id = None
            job.lease_expires_at = None
            if job.cancelled_at is not None:
                job.status = JobStatus.CANCELLED.value
                job.completed_at = db_now
            elif job.attempt_count >= job.max_attempts:
                job.last_error = "Lease expired without worker heartbeat (max attempts reached)."
                job.status = JobStatus.QUARANTINED_DEAD_LETTER.value
                job.completed_at = db_now
            else:
                job.last_error = "Lease expired without worker heartbeat."
                job.status = JobStatus.PENDING.value
                job.available_at = db_now
            reclaimed += 1
        session.flush()
        if reclaimed > 0:
            logger.warning("expired_leases_reclaimed", reclaimed_count=reclaimed)
        return reclaimed

    def reclaim_expired_leases(self) -> int:
        with session_scope(self._session_factory) as session:
            return self.reclaim_expired_leases_in_session(session)
