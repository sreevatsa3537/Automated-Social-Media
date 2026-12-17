"""Comprehensive PostgreSQL 16 concurrency, lease-expiry, fencing, backoff, and cancellation tests."""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from media_platform.control.job_queue import PostgresJobQueue
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.db.models.core import (
    Artifact,
    Channel,
    Job,
    JobStatus,
    ProductionRun,
    Worker,
    WorkerStatus,
    Workspace,
)
from media_platform.db.session import session_scope

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with PostgreSQL 16 running to execute.",
    ),
]


def _seed_workspace_and_workers(
    factory: sessionmaker[Session],
    *,
    num_workers: int = 4,
) -> tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    run_id = uuid.uuid4()
    worker_ids = [uuid.uuid4() for _ in range(num_workers)]

    with session_scope(factory) as session:
        session.add(Workspace(id=ws_id, slug=f"ws-{ws_id.hex[:8]}", name="Test WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))
        session.flush()
        session.add(
            ProductionRun(id=run_id, workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION")
        )
        for idx, wid in enumerate(worker_ids):
            session.add(
                Worker(
                    id=wid,
                    hostname=f"worker-{idx}",
                    os_platform="linux",
                    app_version="0.1.0",
                    capabilities=["ffmpeg_qsv", "kokoro_onnx"],
                    token_hash=f"hash-{wid.hex}",
                )
            )
    return ws_id, run_id, worker_ids


def test_concurrent_enqueue_race_and_workspace_scoped_idempotency(
    pg_session_factory: sessionmaker[Session],
) -> None:
    queue = PostgresJobQueue(pg_session_factory)
    ws1, run1, _ = _seed_workspace_and_workers(pg_session_factory, num_workers=1)
    ws2, run2, _ = _seed_workspace_and_workers(pg_session_factory, num_workers=1)

    def _enqueue(_: int) -> uuid.UUID:
        return queue.enqueue_job(
            workspace_id=ws1,
            production_run_id=run1,
            job_type="RENDER_VIDEO",
            idempotency_key="shared-ep-001",
            payload={"ep": 1},
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        job_ids = list(pool.map(_enqueue, range(8)))

    assert len(set(job_ids)) == 1

    # Same idempotency_key with different payload MUST fail closed
    with pytest.raises(ValidationGateError, match="different payload"):
        queue.enqueue_job(
            workspace_id=ws1,
            production_run_id=run1,
            job_type="RENDER_VIDEO",
            idempotency_key="shared-ep-001",
            payload={"ep": 2},
        )

    # Different workspace with the exact same idempotency_key gets its own distinct job
    ws2_job_id = queue.enqueue_job(
        workspace_id=ws2,
        production_run_id=run2,
        job_type="RENDER_VIDEO",
        idempotency_key="shared-ep-001",
        payload={"ep": 1},
    )
    assert ws2_job_id != job_ids[0]


def test_concurrent_claims_expired_lease_rejection_and_atomic_fencing_rollback(
    pg_session_factory: sessionmaker[Session],
) -> None:
    queue = PostgresJobQueue(pg_session_factory)
    ws_id, run_id, worker_ids = _seed_workspace_and_workers(pg_session_factory, num_workers=4)

    for i in range(12):
        queue.enqueue_job(
            workspace_id=ws_id,
            production_run_id=run_id,
            job_type="RENDER_VIDEO",
            idempotency_key=f"batch-{i}",
            payload={"index": i},
            required_capabilities=["ffmpeg_qsv"],
        )

    def _claim_all(wid: uuid.UUID) -> list[uuid.UUID]:
        claimed: list[uuid.UUID] = []
        while True:
            lease = queue.claim_next_job(
                worker_id=wid,
                worker_capabilities=["ffmpeg_qsv", "kokoro_onnx"],
                lease_seconds=60,
            )
            if lease is None:
                break
            claimed.append(lease.job_id)
        return claimed

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_claim_all, worker_ids))

    all_claimed = [jid for batch in results for jid in batch]
    assert len(all_claimed) == 12
    assert len(set(all_claimed)) == 12

    # Expire all leases deterministically via PostgreSQL NOW() (no flaky sleeps)
    with session_scope(pg_session_factory) as session:
        session.execute(text("UPDATE jobs SET lease_expires_at = NOW() - interval '5 seconds'"))

    # T-Q-03: Even BEFORE the reaper runs, expired lease MUST be rejected on heartbeat and complete
    with session_scope(pg_session_factory) as session:
        sample_job = session.scalar(select(Job).limit(1))
        assert sample_job is not None and sample_job.leased_by_worker_id is not None
        sample_id = sample_job.id
        sample_owner = sample_job.leased_by_worker_id
        sample_token = sample_job.fencing_token

    with pytest.raises(SecurityViolationError, match="expired lease"):
        queue.heartbeat_job(job_id=sample_id, worker_id=sample_owner, fencing_token=sample_token)

    with pytest.raises(SecurityViolationError, match="expired lease"):
        queue.complete_job(job_id=sample_id, worker_id=sample_owner, fencing_token=sample_token)

    # Reclaim and hand over to worker 1 with fencing_token=2
    assert queue.reclaim_expired_leases() == 12
    new_lease = queue.claim_next_job(worker_id=worker_ids[1], lease_seconds=60)
    assert new_lease is not None
    assert new_lease.fencing_token == 2

    # T-Q-04: Stale worker attempting atomic Artifact write + complete_job rolls back completely
    with pytest.raises(SecurityViolationError), session_scope(pg_session_factory) as session:
        session.add(
            Artifact(
                workspace_id=ws_id,
                production_run_id=run_id,
                artifact_type="final_video",
                storage_uri="s3://media-artifacts/stale.mp4",
                sha256_hash="9" * 64,
                byte_size=500,
            )
        )
        queue.complete_job_in_session(
            session,
            job_id=new_lease.job_id,
            worker_id=worker_ids[0],
            fencing_token=1,
        )

    with session_scope(pg_session_factory) as session:
        artifacts = list(session.scalars(select(Artifact)))
        assert artifacts == []

    # Active owner completes job cleanly AND idempotent retry succeeds without error
    queue.complete_job(
        job_id=new_lease.job_id,
        worker_id=worker_ids[1],
        fencing_token=new_lease.fencing_token,
    )
    queue.complete_job(
        job_id=new_lease.job_id,
        worker_id=worker_ids[1],
        fencing_token=new_lease.fencing_token,
    )


def test_backoff_dead_letter_worker_status_and_operator_cancellation(
    pg_session_factory: sessionmaker[Session],
) -> None:
    queue = PostgresJobQueue(pg_session_factory)
    ws_id, run_id, worker_ids = _seed_workspace_and_workers(pg_session_factory, num_workers=2)

    job_id = queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run_id,
        job_type="LLM_SCRIPT",
        idempotency_key="backoff-test",
        payload={},
        max_attempts=2,
    )

    lease1 = queue.claim_next_job(worker_id=worker_ids[0], lease_seconds=60)
    assert lease1 is not None and lease1.job_id == job_id

    # T-Q-05: Retryable failure applies backoff (available_at > clock_timestamp())
    status1 = queue.fail_job(
        job_id=job_id,
        worker_id=worker_ids[0],
        fencing_token=lease1.fencing_token,
        error_message="429 rate limited",
        retryable=True,
        base_backoff_seconds=60,
    )
    assert status1 == JobStatus.PENDING
    assert queue.claim_next_job(worker_id=worker_ids[0], lease_seconds=60) is None

    # Fast-forward available_at, claim attempt 2, fail -> dead letter
    with session_scope(pg_session_factory) as session:
        session.execute(text("UPDATE jobs SET available_at = NOW() - interval '1 second'"))

    lease2 = queue.claim_next_job(worker_id=worker_ids[0], lease_seconds=60)
    assert lease2 is not None and lease2.attempt_count == 2
    status2 = queue.fail_job(
        job_id=job_id,
        worker_id=worker_ids[0],
        fencing_token=lease2.fencing_token,
        error_message="still failing",
        retryable=True,
    )
    assert status2 == JobStatus.QUARANTINED_DEAD_LETTER

    # T-Q-06: DRAINING worker returns None; QUARANTINED worker raises SecurityViolationError
    cancel_job_id = queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run_id,
        job_type="TTS_RENDER",
        idempotency_key="cancel-test",
        payload={},
    )
    with session_scope(pg_session_factory) as session:
        w1 = session.get(Worker, worker_ids[1])
        assert w1 is not None
        w1.status = WorkerStatus.DRAINING.value

    assert queue.claim_next_job(worker_id=worker_ids[1], lease_seconds=60) is None

    with session_scope(pg_session_factory) as session:
        w1 = session.get(Worker, worker_ids[1])
        assert w1 is not None
        w1.status = WorkerStatus.QUARANTINED.value

    with pytest.raises(SecurityViolationError, match="Quarantined worker"):
        queue.claim_next_job(worker_id=worker_ids[1], lease_seconds=60)

    # T-Q-07: Operator cancels running job -> heartbeat signals should_cancel=True
    lease_cancel = queue.claim_next_job(worker_id=worker_ids[0], lease_seconds=60)
    assert lease_cancel is not None and lease_cancel.job_id == cancel_job_id
    assert queue.cancel_job(workspace_id=ws_id, job_id=cancel_job_id, reason="operator stop") is True

    hb = queue.heartbeat_job(
        job_id=cancel_job_id,
        worker_id=worker_ids[0],
        fencing_token=lease_cancel.fencing_token,
    )
    assert hb.should_cancel is True
    with pytest.raises(SecurityViolationError):
        queue.complete_job(
            job_id=cancel_job_id,
            worker_id=worker_ids[0],
            fencing_token=lease_cancel.fencing_token,
        )


def test_cancel_then_immediate_complete_without_heartbeat_does_not_deadlock(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Regression test for AUD-05: complete_job on cancelled LEASED job must not self-deadlock."""
    queue = PostgresJobQueue(pg_session_factory)
    ws_id, run_id, worker_ids = _seed_workspace_and_workers(pg_session_factory, num_workers=1)

    job_id = queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run_id,
        job_type="RENDER_VIDEO",
        idempotency_key="cancel-complete-race",
        payload={"ep": 1},
    )
    lease = queue.claim_next_job(worker_id=worker_ids[0], lease_seconds=60)
    assert lease is not None and lease.job_id == job_id

    # Operator cancels while job is still LEASED; worker calls complete_job BEFORE any heartbeat
    assert queue.cancel_job(workspace_id=ws_id, job_id=job_id, reason="abort now") is True

    with pytest.raises(SecurityViolationError, match="cancelled by operator"):
        queue.complete_job(
            job_id=job_id,
            worker_id=worker_ids[0],
            fencing_token=lease.fencing_token,
        )

    # Job MUST now be durably CANCELLED (no lock_timeout / self-deadlock)
    with session_scope(pg_session_factory) as session:
        job = session.get(Job, job_id)
        assert job is not None
        assert job.status == JobStatus.CANCELLED.value
        assert job.completed_at is not None
