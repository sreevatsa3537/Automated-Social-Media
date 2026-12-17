"""Task queue port contract decoupling job orchestration from queue backends."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict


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


class HeartbeatResult(BaseModel):
    """Response returned on job heartbeat with updated lease deadline and cancellation signal."""

    model_config = ConfigDict(frozen=True)

    lease_expires_at: datetime
    should_cancel: bool = False


class TaskQueuePort(Protocol):
    """Abstract queue port implemented by PostgreSQL today and pluggable brokers if ever required."""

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
    ) -> uuid.UUID: ...

    def claim_next_job(
        self,
        *,
        worker_id: uuid.UUID,
        worker_capabilities: Sequence[str] | None = None,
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
    ) -> HeartbeatResult: ...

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
        base_backoff_seconds: int = 15,
    ) -> str: ...

    def cancel_job(
        self,
        *,
        workspace_id: uuid.UUID,
        job_id: uuid.UUID,
        reason: str = "Cancelled by operator",
    ) -> bool: ...

    def reclaim_expired_leases(self) -> int: ...
