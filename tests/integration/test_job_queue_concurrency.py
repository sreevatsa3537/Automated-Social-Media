"""Integration tests for concurrent PostgreSQL SKIP LOCKED claims and fencing token safety.

Requires Docker PostgreSQL 16 running (`docker compose -f docker/docker-compose.infra.yml up -d`)
and `RUN_INTEGRATION_TESTS=1`.
"""

from __future__ import annotations

import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from media_platform.control.job_queue import PostgresJobQueue
from media_platform.core.config import get_settings
from media_platform.core.errors import SecurityViolationError
from media_platform.db.models.core import Channel, ProductionRun, Worker, Workspace
from media_platform.db.session import create_db_engine, create_session_factory, session_scope

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with Docker PostgreSQL running to execute.",
    ),
]


def test_concurrent_workers_claim_unique_jobs_and_reject_stale_fencing_token() -> None:
    engine = create_db_engine(get_settings().database_url.get_secret_value())
    factory = create_session_factory(engine)
    queue = PostgresJobQueue(factory)

    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    run_id = uuid.uuid4()
    worker_ids = [uuid.uuid4() for _ in range(4)]

    with session_scope(factory) as session:
        session.add(Workspace(id=ws_id, slug=f"ws-{ws_id.hex[:8]}", name="Integration Test WS"))
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))
        session.add(ProductionRun(id=run_id, workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION"))
        for idx, wid in enumerate(worker_ids):
            session.add(
                Worker(
                    id=wid,
                    hostname=f"worker-{idx}",
                    os_platform="windows-11",
                    app_version="0.1.0",
                    capabilities=["ffmpeg_qsv", "kokoro_onnx"],
                    token_hash=f"hash-{wid.hex}",
                )
            )

    for i in range(12):
        queue.enqueue_job(
            workspace_id=ws_id,
            production_run_id=run_id,
            job_type="RENDER_VIDEO",
            idempotency_key=f"test-{run_id.hex}-{i}",
            payload={"index": i},
            required_capabilities=["ffmpeg_qsv"],
        )

    def _claim_all(wid: uuid.UUID) -> list[uuid.UUID]:
        claimed: list[uuid.UUID] = []
        while True:
            lease = queue.claim_next_job(
                worker_id=wid,
                worker_capabilities=["ffmpeg_qsv", "kokoro_onnx"],
                lease_seconds=1,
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

    # Verify expired lease reclamation & stale fencing token rejection
    time.sleep(1.2)
    reclaimed = queue.reclaim_expired_leases()
    assert reclaimed == 12

    new_lease = queue.claim_next_job(
        worker_id=worker_ids[1],
        worker_capabilities=["ffmpeg_qsv"],
        lease_seconds=60,
    )
    assert new_lease is not None
    assert new_lease.fencing_token == 2

    with pytest.raises(SecurityViolationError, match="Stale fencing token"):
        queue.complete_job(
            job_id=new_lease.job_id,
            worker_id=worker_ids[0],
            fencing_token=1,
        )

    queue.complete_job(
        job_id=new_lease.job_id,
        worker_id=worker_ids[1],
        fencing_token=2,
    )
