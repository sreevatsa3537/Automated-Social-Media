"""Live PostgreSQL 16 integration & concurrency tests for WorkerRegistryService and RunLifecycle."""

from __future__ import annotations

import os
import threading
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from media_platform.control.approvals import (
    ApprovalService,
    PublishBundle,
    compute_publish_bundle_sha256,
    sign_approval_record,
)
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.runs import (
    ProductionRunLifecycleService,
    PublicationReceipt,
)
from media_platform.control.workers import (
    PERMANENTLY_REVOKED_TOKEN_HASH,
    WorkerRegistryService,
)
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.db.models.core import (
    ApprovalDecision,
    ApprovalRecord,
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

_KEY_V1 = "k9Xm2Qp7Rv4Wz8Nt1Yb5Hc3Df6Gj0Ls9Ae2Ui4Ox"
_KEY_V2 = "r3Tn8Lp1Vx6Zq4Mw9Kd2Bf7Hj5Cy0Gs8Eu3Qa6Nv"


def _seed_workspace_channel_run(
    factory: sessionmaker[Session],
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    with session_scope(factory) as session:
        session.add(Workspace(id=ws_id, slug=f"ws-{ws_id.hex[:8]}", name="Lifecycle WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))
    runs = ProductionRunLifecycleService(factory)
    created = runs.create_run(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        actor="scheduler",
    )
    return ws_id, ch_id, created.production_run_id


def _walk_to_awaiting_approval(
    runs: ProductionRunLifecycleService,
    ws_id: uuid.UUID,
    run_id: uuid.UUID,
) -> None:
    for target in (
        ProductionRunStatus.SCRIPTING,
        ProductionRunStatus.PRODUCING_ASSETS,
        ProductionRunStatus.RENDERING,
        ProductionRunStatus.QA_CHECK,
        ProductionRunStatus.AWAITING_APPROVAL,
    ):
        runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=target,
            actor="orchestrator",
        )


def _add_video_artifact(
    factory: sessionmaker[Session],
    *,
    ws_id: uuid.UUID,
    run_id: uuid.UUID,
    sha256_hash: str,
    storage_uri: str,
) -> uuid.UUID:
    art_id = uuid.uuid4()
    with session_scope(factory) as session:
        session.add(
            Artifact(
                id=art_id,
                workspace_id=ws_id,
                production_run_id=run_id,
                artifact_type="final_video",
                storage_uri=storage_uri,
                sha256_hash=sha256_hash,
                byte_size=4096,
            )
        )
    return art_id


def test_worker_registry_quarantine_unquarantine_permanent_revocation_and_capability_trust(
    pg_session_factory: sessionmaker[Session],
) -> None:
    registry = WorkerRegistryService(pg_session_factory)
    queue = PostgresJobQueue(pg_session_factory)

    registered = registry.register_worker(
        hostname="lenovo-yoga-pro-7",
        os_platform="windows-11",
        app_version="0.1.0",
        capabilities=["kokoro_onnx"],
        hardware_specs={"cpu": "Core Ultra 9 285H", "ram_gb": 32},
        actor="owner",
    )
    wid = registered.worker.worker_id
    initial_cred = registered.bearer_token.get_secret_value()
    invalid_cred = "x" * 40

    assert registered.worker.status == WorkerStatus.ONLINE
    assert registered.worker.capabilities == ("kokoro_onnx",)

    # Authenticate valid & reject invalid credentials
    authed = registry.authenticate_worker(worker_id=wid, raw_token=initial_cred)
    assert authed.worker_id == wid
    with pytest.raises(SecurityViolationError, match="authentication failed"):
        registry.authenticate_worker(worker_id=wid, raw_token=invalid_cred)

    # Worker heartbeat CANNOT self-escalate authoritative scheduling capabilities
    hb = registry.heartbeat_worker(
        worker_id=wid,
        raw_token=initial_cred,
        declared_capabilities=["ffmpeg_qsv", "kokoro_onnx"],
        probe_version="probe-1.0",
    )
    assert hb.capabilities == ("kokoro_onnx",)
    assert hb.declared_capabilities == ("ffmpeg_qsv", "kokoro_onnx")
    assert hb.capability_probe_version == "probe-1.0"

    # Control-Plane privileged capability update promotes verified capability
    updated = registry.update_capabilities(
        worker_id=wid,
        capabilities=["ffmpeg_qsv", "kokoro_onnx"],
        actor="owner",
    )
    assert updated.capabilities == ("ffmpeg_qsv", "kokoro_onnx")

    # Rotate bearer token -> old credential revoked, new credential accepted
    rotated = registry.rotate_worker_token(worker_id=wid, actor="owner")
    rotated_cred = rotated.bearer_token.get_secret_value()
    assert rotated_cred != initial_cred
    with pytest.raises(SecurityViolationError, match="authentication failed"):
        registry.authenticate_worker(worker_id=wid, raw_token=initial_cred)
    registry.authenticate_worker(worker_id=wid, raw_token=rotated_cred)

    # Seed a job to verify quarantine blocks job claims and old tokens fail UoW auth+claim
    ws_id, _, run_id = _seed_workspace_channel_run(pg_session_factory)
    queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run_id,
        job_type="RENDER_VIDEO",
        idempotency_key="worker-quarantine-job",
        payload={"ep": 1},
        required_capabilities=["ffmpeg_qsv"],
    )

    # Quarantine worker -> blocks auth, heartbeat, direct reactivation, rotation, AND claims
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
        registry.heartbeat_worker(worker_id=wid, raw_token=rotated_cred, revive_offline=True)
    with pytest.raises(SecurityViolationError, match="unquarantine_worker_with_token_rotation"):
        registry.set_worker_status(
            worker_id=wid,
            status=WorkerStatus.ONLINE,
            actor="owner",
            reason="attempt unsafe direct reactivation",
        )
    with pytest.raises(SecurityViolationError, match="QUARANTINED"):
        registry.rotate_worker_token(worker_id=wid, actor="owner")
    with pytest.raises(SecurityViolationError, match="Quarantined worker"):
        queue.claim_next_job(worker_id=wid, lease_seconds=60)

    # Atomic privileged unquarantine + fresh token rotation
    recovered = registry.unquarantine_worker_with_token_rotation(
        worker_id=wid,
        actor="security_admin",
        reason="host wiped and credentials re-provisioned",
        target_status=WorkerStatus.ONLINE,
    )
    recovered_cred = recovered.bearer_token.get_secret_value()
    assert recovered.worker.status == WorkerStatus.ONLINE
    assert recovered_cred != rotated_cred

    # Compromised pre-quarantine token MUST remain rejected after unquarantine
    with pytest.raises(SecurityViolationError, match="authentication failed"):
        registry.authenticate_worker(worker_id=wid, raw_token=rotated_cred)

    # Fresh rotated token works in single-transaction authenticated job claim
    with session_scope(pg_session_factory) as session:
        registry.authenticate_worker_in_session(
            session,
            worker_id=wid,
            raw_token=recovered_cred,
            allow_statuses={WorkerStatus.ONLINE},
            for_update=True,
        )
        lease = queue.claim_next_job_in_session(session, worker_id=wid, lease_seconds=60)
        assert lease is not None
        assert lease.production_run_id == run_id

    # Permanent revocation destroys token_hash and blocks any future unquarantine
    revoked = registry.permanently_revoke_worker(
        worker_id=wid,
        actor="security_admin",
        reason="hardware decommissioned permanently",
    )
    assert revoked.status == WorkerStatus.QUARANTINED
    with session_scope(pg_session_factory) as session:
        row = session.get(Worker, wid)
        assert row is not None and row.token_hash == PERMANENTLY_REVOKED_TOKEN_HASH

    with pytest.raises(SecurityViolationError, match="authentication failed"):
        registry.authenticate_worker(worker_id=wid, raw_token=recovered_cred)
    with pytest.raises(SecurityViolationError, match="permanently revoked"):
        registry.unquarantine_worker_with_token_rotation(
            worker_id=wid,
            actor="security_admin",
            reason="attempted undo of permanent revocation",
        )

    # Audit events captured all privileged lifecycle operations
    with session_scope(pg_session_factory) as session:
        event_types = set(
            session.scalars(select(AuditEvent.event_type).where(AuditEvent.resource_type == "worker"))
        )
    assert {
        "WORKER_REGISTERED",
        "WORKER_TOKEN_ROTATED",
        "WORKER_CAPABILITIES_UPDATED",
        "WORKER_STATUS_QUARANTINED",
        "WORKER_UNQUARANTINED_TOKEN_ROTATED",
        "WORKER_PERMANENTLY_REVOKED",
    }.issubset(event_types)


def test_worker_auth_and_heartbeat_concurrency_races_on_postgres(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Deterministic PostgreSQL locking tests proving auth/heartbeat serialize against revocation."""
    registry = WorkerRegistryService(pg_session_factory)
    queue = PostgresJobQueue(pg_session_factory)

    # --- Race 1: Authentication racing with simultaneous token rotation ---
    reg1 = registry.register_worker(
        hostname="race-rot-worker",
        os_platform="linux",
        app_version="0.1.0",
        capabilities=["ffmpeg_qsv"],
        actor="owner",
    )
    w1_id = reg1.worker.worker_id
    w1_old_cred = reg1.bearer_token.get_secret_value()

    rot_locked = threading.Event()
    auth_started = threading.Event()
    rot_result: list[str] = []
    auth_errors: list[BaseException] = []

    def _rotate_slowly() -> None:
        with session_scope(pg_session_factory) as session:
            rotated = registry.rotate_worker_token_in_session(
                session,
                worker_id=w1_id,
                actor="owner",
            )
            rot_result.append(rotated.bearer_token.get_secret_value())
            rot_locked.set()
            auth_started.wait(timeout=5.0)
            # Hold lock briefly so concurrent authenticate_worker blocks on FOR SHARE
            threading.Event().wait(0.15)

    def _auth_with_stale_cred() -> None:
        rot_locked.wait(timeout=5.0)
        auth_started.set()
        try:
            registry.authenticate_worker(worker_id=w1_id, raw_token=w1_old_cred)
        except BaseException as exc:
            auth_errors.append(exc)

    t_rot = threading.Thread(target=_rotate_slowly)
    t_auth = threading.Thread(target=_auth_with_stale_cred)
    t_rot.start()
    t_auth.start()
    t_rot.join(timeout=10.0)
    t_auth.join(timeout=10.0)

    assert len(rot_result) == 1
    assert len(auth_errors) == 1
    assert isinstance(auth_errors[0], SecurityViolationError)

    # Stale token attempting protected UoW claim after rotation commits is rejected
    ws_id, _, run_id = _seed_workspace_channel_run(pg_session_factory)
    queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run_id,
        job_type="RENDER_VIDEO",
        idempotency_key="race-stale-claim",
        payload={"ep": 1},
        required_capabilities=["ffmpeg_qsv"],
    )
    with pytest.raises(SecurityViolationError, match="authentication failed"), session_scope(
        pg_session_factory
    ) as session:
        registry.authenticate_worker_in_session(
            session,
            worker_id=w1_id,
            raw_token=w1_old_cred,
            allow_statuses={WorkerStatus.ONLINE},
            for_update=True,
        )
        queue.claim_next_job_in_session(session, worker_id=w1_id, lease_seconds=60)

    # --- Race 2 & 3: Authentication AND Heartbeat racing with simultaneous quarantine ---
    reg2 = registry.register_worker(
        hostname="race-quar-worker",
        os_platform="linux",
        app_version="0.1.0",
        capabilities=["ffmpeg_qsv"],
        actor="owner",
    )
    w2_id = reg2.worker.worker_id
    w2_cred = reg2.bearer_token.get_secret_value()

    quar_locked = threading.Event()
    readers_started = threading.Barrier(3)
    quar_auth_err: list[BaseException] = []
    quar_hb_err: list[BaseException] = []

    def _quarantine_slowly() -> None:
        with session_scope(pg_session_factory) as session:
            registry.set_worker_status_in_session(
                session,
                worker_id=w2_id,
                status=WorkerStatus.QUARANTINED,
                actor="owner",
                reason="concurrent compromise detected",
            )
            quar_locked.set()
            readers_started.wait(timeout=5.0)
            threading.Event().wait(0.15)

    def _auth_during_quarantine() -> None:
        quar_locked.wait(timeout=5.0)
        readers_started.wait(timeout=5.0)
        try:
            registry.authenticate_worker(worker_id=w2_id, raw_token=w2_cred)
        except BaseException as exc:
            quar_auth_err.append(exc)

    def _heartbeat_during_quarantine() -> None:
        quar_locked.wait(timeout=5.0)
        readers_started.wait(timeout=5.0)
        try:
            registry.heartbeat_worker(worker_id=w2_id, raw_token=w2_cred)
        except BaseException as exc:
            quar_hb_err.append(exc)

    t_q = threading.Thread(target=_quarantine_slowly)
    t_qa = threading.Thread(target=_auth_during_quarantine)
    t_qh = threading.Thread(target=_heartbeat_during_quarantine)
    t_q.start()
    t_qa.start()
    t_qh.start()
    t_q.join(timeout=10.0)
    t_qa.join(timeout=10.0)
    t_qh.join(timeout=10.0)

    assert len(quar_auth_err) == 1 and isinstance(quar_auth_err[0], SecurityViolationError)
    assert len(quar_hb_err) == 1 and isinstance(quar_hb_err[0], SecurityViolationError)

    # --- Race 4: Heartbeat racing with stale-worker reaper (FOR UPDATE SKIP LOCKED) ---
    reg3 = registry.register_worker(
        hostname="race-reaper-worker",
        os_platform="linux",
        app_version="0.1.0",
        capabilities=["ffmpeg_qsv"],
        actor="owner",
    )
    w3_id = reg3.worker.worker_id
    w3_cred = reg3.bearer_token.get_secret_value()

    with session_scope(pg_session_factory) as session:
        session.execute(
            text(
                "UPDATE workers SET last_heartbeat_at = NOW() - interval '10 minutes' "
                "WHERE id = :wid"
            ),
            {"wid": w3_id},
        )

    hb_locked = threading.Event()
    reaper_done = threading.Event()
    reaped_counts: list[int] = []

    def _heartbeat_holding_lock() -> None:
        with session_scope(pg_session_factory) as session:
            registry.heartbeat_worker_in_session(session, worker_id=w3_id, raw_token=w3_cred)
            hb_locked.set()
            reaper_done.wait(timeout=5.0)

    def _run_reaper_while_hb_active() -> None:
        hb_locked.wait(timeout=5.0)
        reaped_counts.append(registry.reap_stale_workers(stale_after_seconds=180))
        reaper_done.set()

    t_hb = threading.Thread(target=_heartbeat_holding_lock)
    t_reap = threading.Thread(target=_run_reaper_while_hb_active)
    t_hb.start()
    t_reap.start()
    t_hb.join(timeout=10.0)
    t_reap.join(timeout=10.0)

    # Reaper MUST skip the locked actively heartbeating worker and worker MUST stay ONLINE
    assert reaped_counts == [0]
    with session_scope(pg_session_factory) as session:
        w3_row = session.get(Worker, w3_id)
        assert w3_row is not None and w3_row.status == WorkerStatus.ONLINE.value


def test_approval_cryptographic_enforcement_rotation_and_bypass_removal(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Verify APPROVED requires cryptographic HMAC verification (no forged/wrong-key bypass)."""
    ws_id, ch_id, run_id = _seed_workspace_channel_run(pg_session_factory)
    video_sha = "a" * 64
    art_id = _add_video_artifact(
        pg_session_factory,
        ws_id=ws_id,
        run_id=run_id,
        sha256_hash=video_sha,
        storage_uri="s3://media-artifacts/ep1-v1.mp4",
    )

    # Lifecycle without ApprovalService fails closed on APPROVED
    unconfigured_runs = ProductionRunLifecycleService(pg_session_factory)
    _walk_to_awaiting_approval(unconfigured_runs, ws_id, run_id)

    bundle = PublishBundle(
        workspace_id=ws_id,
        channel_id=ch_id,
        production_run_id=run_id,
        video_artifact_id=art_id,
        video_sha256=video_sha,
        title="The 13th Voicemail - Ep 1",
        description="Serialized thriller Short.",
        tags=("thriller", "shorts"),
    )
    bundle_sha = compute_publish_bundle_sha256(bundle)

    # 1. Insert a FORGED active ApprovalRecord (invalid HMAC) directly into Postgres
    forged_id = uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(
            ApprovalRecord(
                id=forged_id,
                workspace_id=ws_id,
                production_run_id=run_id,
                video_artifact_id=art_id,
                approved_video_sha256=video_sha,
                approved_bundle_sha256=bundle_sha,
                approval_signature="0" * 64,
                signing_key_id="k1",
                signature_version="v2",
                decision=ApprovalDecision.APPROVED.value,
                reviewer_id="owner",
                signed_at=datetime.now(UTC),
            )
        )

    approvals_v1 = ApprovalService(
        signing_key=_KEY_V1,
        signing_key_id="k1",
        authorized_reviewers={"owner"},
    )
    runs_v1 = ProductionRunLifecycleService(pg_session_factory, approval_service=approvals_v1)

    # Attempting to pass removed bypass parameter raises TypeError
    with pytest.raises(TypeError):
        runs_v1.transition_run(  # type: ignore[call-arg]
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            require_active_approval=False,
        )

    # Unconfigured lifecycle service fails closed
    with pytest.raises(SecurityViolationError, match="no ApprovalService configured"):
        unconfigured_runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=bundle,
        )

    # Missing explicit PublishBundle fails closed
    with pytest.raises(SecurityViolationError, match="explicit PublishBundle is required"):
        runs_v1.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
        )

    # Forged HMAC row is REJECTED even though active APPROVED row exists
    with pytest.raises(SecurityViolationError, match="HMAC signature verification failed"):
        runs_v1.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=bundle,
        )

    # 2. Replace with a record signed with wrong signing_key_id ("unknown_kid") -> REJECTED
    wrong_kid_id = uuid.uuid4()
    now_utc = datetime.now(UTC)
    with session_scope(pg_session_factory) as session:
        forged_row = session.get(ApprovalRecord, forged_id)
        assert forged_row is not None
        forged_row.invalidated_at = now_utc
        session.flush()
        session.add(
            ApprovalRecord(
                id=wrong_kid_id,
                workspace_id=ws_id,
                production_run_id=run_id,
                video_artifact_id=art_id,
                approved_video_sha256=video_sha,
                approved_bundle_sha256=bundle_sha,
                approval_signature=sign_approval_record(
                    signing_key=_KEY_V1,
                    workspace_id=ws_id,
                    production_run_id=run_id,
                    video_artifact_id=art_id,
                    approved_video_sha256=video_sha,
                    approved_bundle_sha256=bundle_sha,
                    decision=ApprovalDecision.APPROVED.value,
                    reviewer_id="owner",
                    signed_at=now_utc,
                    approval_id=wrong_kid_id,
                    signing_key_id="unknown_kid",
                    signature_version="v2",
                ),
                signing_key_id="unknown_kid",
                signature_version="v2",
                decision=ApprovalDecision.APPROVED.value,
                reviewer_id="owner",
                signed_at=now_utc,
            )
        )

    with pytest.raises(SecurityViolationError, match="HMAC signature verification failed"):
        runs_v1.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=bundle,
        )

    # 3. Record genuine k1 v2 approval -> verify rotated k2 service accepts it via verification_keys
    with session_scope(pg_session_factory) as session:
        approvals_v1.record_decision_in_session(
            session,
            bundle=bundle,
            decision=ApprovalDecision.APPROVED,
            reviewer_id="owner",
        )

    # Modified metadata bundle fails even with genuine active approval
    tampered_bundle = bundle.model_copy(update={"title": "Edited Title After Review"})
    with pytest.raises(SecurityViolationError, match="metadata or channel changed"):
        runs_v1.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=tampered_bundle,
        )

    approvals_v2_rotated = ApprovalService(
        signing_key=_KEY_V2,
        signing_key_id="k2",
        verification_keys={"k1": _KEY_V1},
        authorized_reviewers={"owner"},
    )
    runs_v2 = ProductionRunLifecycleService(
        pg_session_factory,
        approval_service=approvals_v2_rotated,
    )
    approved = runs_v2.transition_run(
        workspace_id=ws_id,
        production_run_id=run_id,
        target_status=ProductionRunStatus.APPROVED,
        actor="owner",
        publish_bundle=bundle,
    )
    assert approved.status == ProductionRunStatus.APPROVED


def test_approval_revision_binding_rework_invalidation_and_publication_receipt(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Verify rework invalidates Approval A, blocks Artifact B under A, and gates PUBLISHED."""
    ws_id, ch_id, run_id = _seed_workspace_channel_run(pg_session_factory)
    approvals = ApprovalService(
        signing_key=_KEY_V1,
        signing_key_id="k1",
        authorized_reviewers={"owner"},
    )
    runs = ProductionRunLifecycleService(pg_session_factory, approval_service=approvals)
    _walk_to_awaiting_approval(runs, ws_id, run_id)

    # 1. Produce & approve Artifact A
    sha_a = "a" * 64
    art_a_id = _add_video_artifact(
        pg_session_factory,
        ws_id=ws_id,
        run_id=run_id,
        sha256_hash=sha_a,
        storage_uri="s3://media-artifacts/ep1-rev-a.mp4",
    )
    bundle_a = PublishBundle(
        workspace_id=ws_id,
        channel_id=ch_id,
        production_run_id=run_id,
        video_artifact_id=art_a_id,
        video_sha256=sha_a,
        title="Ep 1 Revision A",
        tags=("thriller",),
    )
    with session_scope(pg_session_factory) as session:
        rec_a = approvals.record_decision_in_session(
            session,
            bundle=bundle_a,
            decision=ApprovalDecision.APPROVED,
            reviewer_id="owner",
        )
        approval_a_id = rec_a.id
        runs.transition_run_in_session(
            session,
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=bundle_a,
        )

    # Generic transition_run(..., target_status=PUBLISHED) is strictly forbidden
    with pytest.raises(SecurityViolationError, match="Generic lifecycle transition to PUBLISHED"):
        runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.PUBLISHED,
            actor="publisher",
        )

    # 2. Trigger production rework: APPROVED -> AWAITING_APPROVAL -> RENDERING -> QA -> AWAITING
    runs.transition_run(
        workspace_id=ws_id,
        production_run_id=run_id,
        target_status=ProductionRunStatus.AWAITING_APPROVAL,
        actor="owner",
        reason="rework visuals",
    )

    # Approval A MUST be invalidated immediately upon leaving APPROVED
    with session_scope(pg_session_factory) as session:
        row_a = session.get(ApprovalRecord, approval_a_id)
        assert row_a is not None and row_a.invalidated_at is not None

    for stage in (
        ProductionRunStatus.RENDERING,
        ProductionRunStatus.QA_CHECK,
        ProductionRunStatus.AWAITING_APPROVAL,
    ):
        runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=stage,
            actor="orchestrator",
        )

    # 3. Generate Artifact B; attempting APPROVED or PUBLISHED using old Approval A fails closed
    sha_b = "b" * 64
    art_b_id = _add_video_artifact(
        pg_session_factory,
        ws_id=ws_id,
        run_id=run_id,
        sha256_hash=sha_b,
        storage_uri="s3://media-artifacts/ep1-rev-b.mp4",
    )
    bundle_b = PublishBundle(
        workspace_id=ws_id,
        channel_id=ch_id,
        production_run_id=run_id,
        video_artifact_id=art_b_id,
        video_sha256=sha_b,
        title="Ep 1 Revision B",
        tags=("thriller", "noir"),
    )

    with pytest.raises(SecurityViolationError, match="No active APPROVED ApprovalRecord"):
        runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=bundle_a,
        )

    with pytest.raises(SecurityViolationError, match="No active APPROVED ApprovalRecord"):
        runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=bundle_b,
        )

    # 4. Approve Artifact B, verify Artifact A cannot publish under B's approval, then publish B
    with session_scope(pg_session_factory) as session:
        approvals.record_decision_in_session(
            session,
            bundle=bundle_b,
            decision=ApprovalDecision.APPROVED,
            reviewer_id="owner",
        )
        runs.transition_run_in_session(
            session,
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=bundle_b,
        )

    receipt_b = PublicationReceipt(
        platform="youtube",
        remote_media_id="yt_short_rev_b_001",
        idempotency_key="pub-ep1-rev-b-yt",
        published_url="https://youtube.com/shorts/yt_short_rev_b_001",
    )

    # Attempting to publish Artifact A while Artifact B is approved MUST fail closed
    with pytest.raises(SecurityViolationError, match="does not match target"):
        runs.record_publication(
            workspace_id=ws_id,
            production_run_id=run_id,
            publish_bundle=bundle_a,
            live_video_sha256=sha_a,
            receipt=receipt_b,
            actor="publisher",
        )

    # Publishing Artifact B with valid receipt succeeds
    pub1 = runs.record_publication(
        workspace_id=ws_id,
        production_run_id=run_id,
        publish_bundle=bundle_b,
        live_video_sha256=sha_b,
        receipt=receipt_b,
        actor="publisher",
    )
    assert pub1.status == ProductionRunStatus.PUBLISHED

    # Re-recording identical receipt is idempotent
    pub2 = runs.record_publication(
        workspace_id=ws_id,
        production_run_id=run_id,
        publish_bundle=bundle_b,
        live_video_sha256=sha_b,
        receipt=receipt_b,
        actor="publisher",
    )
    assert pub2.status == ProductionRunStatus.PUBLISHED

    # Conflicting duplicate publication attempt fails closed
    conflicting_receipt = receipt_b.model_copy(update={"remote_media_id": "yt_duplicate_999"})
    with pytest.raises(SecurityViolationError, match="Duplicate publication conflict"):
        runs.record_publication(
            workspace_id=ws_id,
            production_run_id=run_id,
            publish_bundle=bundle_b,
            live_video_sha256=sha_b,
            receipt=conflicting_receipt,
            actor="publisher",
        )

    # PUBLISHED remains strictly terminal
    with pytest.raises(ValidationGateError, match="Illegal ProductionRun transition"):
        runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.FAILED,
            actor="operator",
        )

    # Verify idempotent no-op transition cannot mutate production_package
    ws2, ch2, run2 = _seed_workspace_channel_run(pg_session_factory)
    runs.transition_run(
        workspace_id=ws2,
        production_run_id=run2,
        target_status=ProductionRunStatus.SCRIPTING,
        actor="orchestrator",
    )
    with pytest.raises(ValidationGateError, match="cannot mutate production_package"):
        runs.transition_run(
            workspace_id=ws2,
            production_run_id=run2,
            target_status=ProductionRunStatus.SCRIPTING,
            actor="orchestrator",
            production_package={"tampered": True},
            allow_idempotent=True,
        )

    with session_scope(pg_session_factory) as session:
        events = list(
            session.scalars(
                select(AuditEvent.event_type).where(
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.resource_id == str(run_id),
                )
            )
        )
    assert "APPROVAL_INVALIDATED" in events
    assert "PRODUCTION_RUN_PUBLISHED" in events
