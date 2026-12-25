"""Live PostgreSQL 16 integration tests for WorkerRegistryService and ProductionRunLifecycleService."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from media_platform.control.approvals import ApprovalService, PublishBundle
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.runs import ProductionRunLifecycleService
from media_platform.control.workers import WorkerRegistryService
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.db.models.core import (
    ApprovalDecision,
    Artifact,
    AuditEvent,
    Channel,
    ProductionRun,
    ProductionRunStatus,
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

_SIGNING_MATERIAL = "k9Xm2Qp7Rv4Wz8Nt1Yb5Hc3Df6Gj0Ls9Ae2Ui4Ox"


def test_worker_registry_auth_rotation_quarantine_and_stale_reaping(
    pg_session_factory: sessionmaker[Session],
) -> None:
    registry = WorkerRegistryService(pg_session_factory)
    queue = PostgresJobQueue(pg_session_factory)

    registered = registry.register_worker(
        hostname="lenovo-yoga-pro-7",
        os_platform="windows-11",
        app_version="0.1.0",
        capabilities=["FFMPEG_QSV", "kokoro_onnx"],
        hardware_specs={"cpu": "Core Ultra 9 285H", "ram_gb": 32},
        actor="owner",
    )
    wid = registered.worker.worker_id
    initial_cred = registered.bearer_token.get_secret_value()

    assert registered.worker.status == WorkerStatus.ONLINE
    assert registered.worker.capabilities == ("ffmpeg_qsv", "kokoro_onnx")

    # Authenticate valid & reject invalid credentials
    authed = registry.authenticate_worker(worker_id=wid, raw_token=initial_cred)
    assert authed.worker_id == wid
    with pytest.raises(SecurityViolationError, match="authentication failed"):
        registry.authenticate_worker(worker_id=wid, raw_token="x" * 40)

    # Rotate bearer token -> old credential revoked, new credential accepted
    rotated = registry.rotate_worker_token(worker_id=wid, actor="owner")
    rotated_cred = rotated.bearer_token.get_secret_value()
    assert rotated_cred != initial_cred
    with pytest.raises(SecurityViolationError, match="authentication failed"):
        registry.authenticate_worker(worker_id=wid, raw_token=initial_cred)
    registry.authenticate_worker(worker_id=wid, raw_token=rotated_cred)

    # Capability update persists normalized tags
    updated = registry.update_capabilities(
        worker_id=wid,
        capabilities=["ffmpeg_qsv", "kokoro_onnx", "whisper_cpp"],
        actor="owner",
    )
    assert updated.capabilities == ("ffmpeg_qsv", "kokoro_onnx", "whisper_cpp")

    # Seed workspace/channel/run + job so we can verify quarantine revokes job claims too
    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    run_id = uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"ws-{ws_id.hex[:8]}", name="Worker Test WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))
        session.flush()
        session.add(
            ProductionRun(
                id=run_id,
                workspace_id=ws_id,
                channel_id=ch_id,
                engine_type="FICTION",
            )
        )
    queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run_id,
        job_type="RENDER_VIDEO",
        idempotency_key="worker-quarantine-job",
        payload={"ep": 1},
        required_capabilities=["ffmpeg_qsv"],
    )

    # Quarantine worker -> blocks auth, heartbeat, rotation, AND job claims
    quarantined = registry.set_worker_status(
        worker_id=wid,
        status=WorkerStatus.QUARANTINED,
        actor="owner",
        reason="suspected credential leak",
    )
    assert quarantined.status == WorkerStatus.QUARANTINED

    with pytest.raises(SecurityViolationError, match="QUARANTINED"):
        registry.authenticate_worker(worker_id=wid, raw_token=rotated_cred)
    with pytest.raises(SecurityViolationError, match="Quarantined worker"):
        registry.heartbeat_worker(worker_id=wid, raw_token=rotated_cred)
    with pytest.raises(SecurityViolationError, match="QUARANTINED"):
        registry.rotate_worker_token(worker_id=wid, actor="owner")
    with pytest.raises(SecurityViolationError, match="Quarantined worker"):
        queue.claim_next_job(worker_id=wid, lease_seconds=60)

    # Register second worker, age its heartbeat, reap stale -> OFFLINE (quarantined untouched)
    worker2 = registry.register_worker(
        hostname="secondary-worker",
        os_platform="linux",
        app_version="0.1.0",
        capabilities=["ffmpeg_qsv"],
        actor="owner",
    )
    w2_id = worker2.worker.worker_id
    w2_cred = worker2.bearer_token.get_secret_value()

    with session_scope(pg_session_factory) as session:
        session.execute(
            text(
                "UPDATE workers SET last_heartbeat_at = NOW() - interval '10 minutes' "
                "WHERE id = :wid"
            ),
            {"wid": w2_id},
        )

    reaped = registry.reap_stale_workers(stale_after_seconds=180)
    assert reaped == 1

    with session_scope(pg_session_factory) as session:
        w1_row = session.get(Worker, wid)
        w2_row = session.get(Worker, w2_id)
        assert w1_row is not None and w1_row.status == WorkerStatus.QUARANTINED.value
        assert w2_row is not None and w2_row.status == WorkerStatus.OFFLINE.value

    with pytest.raises(SecurityViolationError, match="Offline worker"):
        registry.heartbeat_worker(worker_id=w2_id, raw_token=w2_cred, revive_offline=False)

    revived = registry.heartbeat_worker(worker_id=w2_id, raw_token=w2_cred, revive_offline=True)
    assert revived.status == WorkerStatus.ONLINE

    # Revived worker can claim the pending job
    lease = queue.claim_next_job(worker_id=w2_id, lease_seconds=60)
    assert lease is not None
    assert lease.production_run_id == run_id

    # Verify AuditEvents were recorded for worker lifecycle operations
    with session_scope(pg_session_factory) as session:
        event_types = set(
            session.scalars(select(AuditEvent.event_type).where(AuditEvent.resource_type == "worker"))
        )
    assert {
        "WORKER_REGISTERED",
        "WORKER_TOKEN_ROTATED",
        "WORKER_CAPABILITIES_UPDATED",
        "WORKER_STATUS_QUARANTINED",
        "WORKER_REAPED_OFFLINE",
        "WORKER_REVIVED",
    }.issubset(event_types)


def test_production_run_lifecycle_enforces_transitions_approval_gate_and_audit_log(
    pg_session_factory: sessionmaker[Session],
) -> None:
    runs = ProductionRunLifecycleService(pg_session_factory)
    approvals = ApprovalService(
        signing_key=_SIGNING_MATERIAL,
        authorized_reviewers={"owner"},
    )

    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"ws-{ws_id.hex[:8]}", name="Run Lifecycle WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    created = runs.create_run(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        actor="scheduler",
    )
    run_id = created.production_run_id
    assert created.status == ProductionRunStatus.CREATED

    # Illegal shortcut is rejected without mutating DB state
    with pytest.raises(ValidationGateError, match="Illegal ProductionRun transition"):
        runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.PUBLISHED,
            actor="rogue",
        )

    # Walk through budget pause -> resume -> scripting -> assets -> render -> QA -> awaiting approval
    for target in (
        ProductionRunStatus.PAUSED_BUDGET_LIMIT,
        ProductionRunStatus.SCRIPTING,
        ProductionRunStatus.PRODUCING_ASSETS,
        ProductionRunStatus.RENDERING,
        ProductionRunStatus.QA_CHECK,
        ProductionRunStatus.AWAITING_APPROVAL,
    ):
        snap = runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=target,
            actor="orchestrator",
        )
        assert snap.status == target

    # Transitioning to APPROVED without a signed ApprovalRecord fails closed
    with pytest.raises(SecurityViolationError, match="active APPROVED ApprovalRecord"):
        runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
        )

    # Create final_video artifact and atomically record approval + transition to APPROVED
    art_id = uuid.uuid4()
    video_sha = "c" * 64
    with session_scope(pg_session_factory) as session:
        session.add(
            Artifact(
                id=art_id,
                workspace_id=ws_id,
                production_run_id=run_id,
                artifact_type="final_video",
                storage_uri="s3://media-artifacts/ep1.mp4",
                sha256_hash=video_sha,
                byte_size=4096,
            )
        )
        session.flush()

        bundle = PublishBundle(
            workspace_id=ws_id,
            channel_id=ch_id,
            production_run_id=run_id,
            video_artifact_id=art_id,
            video_sha256=video_sha,
            title="The 13th Voicemail - Ep 1",
            description="Serialized psychological thriller Short.",
            tags=("thriller", "shorts"),
        )
        approvals.record_decision_in_session(
            session,
            bundle=bundle,
            decision=ApprovalDecision.APPROVED,
            reviewer_id="owner",
        )
        approved_snap = runs.transition_run_in_session(
            session,
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            reason="human review passed",
        )
        assert approved_snap.status == ProductionRunStatus.APPROVED

    # Transition APPROVED -> PUBLISHED succeeds, and PUBLISHED is strictly terminal
    published = runs.transition_run(
        workspace_id=ws_id,
        production_run_id=run_id,
        target_status=ProductionRunStatus.PUBLISHED,
        actor="publisher",
    )
    assert published.status == ProductionRunStatus.PUBLISHED

    with pytest.raises(ValidationGateError, match="Illegal ProductionRun transition"):
        runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.FAILED,
            actor="operator",
        )

    with session_scope(pg_session_factory) as session:
        events = list(
            session.scalars(
                select(AuditEvent).where(
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.resource_id == str(run_id),
                )
            )
        )
    event_types = [e.event_type for e in events]
    assert "PRODUCTION_RUN_CREATED" in event_types
    assert "APPROVAL_APPROVED" in event_types
    assert event_types.count("PRODUCTION_RUN_TRANSITION") == 8
