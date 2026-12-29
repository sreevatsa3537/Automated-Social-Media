"""Live PostgreSQL 16 + S3/Silo + FFmpeg integration tests for Phase 4B.1 & Admin Policy."""

from __future__ import annotations

import hashlib
import os
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)
from media_platform.adapters.storage import S3MinioStorageAdapter
from media_platform.contracts.production_package import (
    AudioMixDirective,
    ProductionPackageV1,
    PublishMetadata,
    SceneDirective,
)
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.provider_policy import ProviderPolicy, ProviderPolicyService
from media_platform.control.runs import ProductionRunLifecycleService
from media_platform.control.storage_gc import ArtifactGarbageCollector
from media_platform.control.workers import WorkerRegistryService
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.db.models.core import (
    Artifact,
    AuditEvent,
    Channel,
    Job,
    JobStatus,
    ProductionRunStatus,
    Workspace,
)
from media_platform.db.session import session_scope
from media_platform.ports.queue import LeasedJob
from media_platform.ports.storage import build_content_addressed_key
from media_platform.production import (
    CancellationToken,
    FFmpegRenderer,
    MediaProductionPipeline,
)
from media_platform.worker import RENDER_SHORT_JOB_TYPE, MediaRenderWorker

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with Postgres 16, S3/Silo, and FFmpeg running.",
    ),
]


def _make_silo_adapter() -> S3MinioStorageAdapter:
    return S3MinioStorageAdapter(
        endpoint_url=os.environ.get("S3_ENDPOINT_URL", "http://127.0.0.1:9000"),
        region=os.environ.get("S3_REGION", "us-east-1"),
        bucket=os.environ.get("S3_BUCKET", "media-artifacts"),
        access_key_id=os.environ.get("S3_ACCESS_KEY_ID", "minioadmin"),
        secret_access_key=os.environ.get("S3_SECRET_ACCESS_KEY", "minioadmin_change_me"),
    )


def _sample_package(
    ws_id: uuid.UUID,
    ch_id: uuid.UUID,
    *,
    engine_type: str = "FICTION",
    title: str = "Binding Test Short",
    narration_suffix: str = "",
) -> ProductionPackageV1:
    return ProductionPackageV1(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type=engine_type,  # type: ignore[arg-type]
        source_reference_id=f"hardening:{title.lower().replace(' ', '-')}",
        hook_text="The dead line buzzed at two AM.",
        scenes=(
            SceneDirective(
                scene_index=0,
                narration_text=f"The dead line buzzed at two AM.{narration_suffix}",
                visual_prompt="Dim hallway with dead landline",
                camera_motion="zoom_in",
                transition_in="cut",
                min_duration_sec=2.0,
            ),
            SceneDirective(
                scene_index=1,
                narration_text=f"Brass dust glittered beneath the deadbolt.{narration_suffix}",
                visual_prompt="Flashlight beam across brass dust",
                camera_motion="pan_right",
                transition_in="fade",
                min_duration_sec=2.0,
            ),
        ),
        audio_mix=AudioMixDirective(
            voice_id="kokoro_af_heart",
            bgm_mood="dark_tension",
            target_lufs=-14.0,
            subtitle_margin_v=440,
        ),
        publish_metadata=PublishMetadata(title=title),
    )


def _seed_worker(
    factory: sessionmaker[Session],
    *,
    capabilities: list[str] | None = None,
) -> tuple[uuid.UUID, Any]:
    reg = WorkerRegistryService(factory).register_worker(
        hostname="hardening-worker",
        os_platform="linux",
        app_version="0.1.0",
        capabilities=capabilities if capabilities is not None else ["ffmpeg_cpu"],
        actor="operator",
    )
    return reg.worker.worker_id, reg.bearer_token


def _make_worker(
    factory: sessionmaker[Session],
    storage: S3MinioStorageAdapter,
    *,
    worker_id: uuid.UUID,
    bearer_token: Any,
    scratch_dir: Path,
    pipeline: MediaProductionPipeline | None = None,
    heartbeat_interval_seconds: float = 0.25,
    active_visual_provider: str | None = None,
) -> MediaRenderWorker:
    pipe = pipeline or MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=SyntheticVisualAdapter(),
        bgm=SyntheticBGMAdapter(),
        storage=storage,
        allow_placeholder_visuals=True,
        platform_git_sha="phase4b1-pg",
    )
    return MediaRenderWorker(
        worker_id=worker_id,
        bearer_token=bearer_token,
        session_factory=factory,
        job_queue=PostgresJobQueue(factory),
        worker_registry=WorkerRegistryService(factory),
        run_lifecycle=ProductionRunLifecycleService(factory),
        pipeline=pipe,
        scratch_dir=scratch_dir,
        lease_seconds=120,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
        min_free_disk_gb=0.1,
        prefer_qsv=False,
        active_visual_provider=active_visual_provider,
    )


def test_package_to_production_run_strict_binding_rejects_all_mismatches(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = _make_silo_adapter()
    storage.ensure_bucket()
    wid, token = _seed_worker(pg_session_factory)
    runs = ProductionRunLifecycleService(pg_session_factory)
    worker = _make_worker(
        pg_session_factory,
        storage,
        worker_id=wid,
        bearer_token=token,
        scratch_dir=tmp_path / "scratch",
    )

    ws1, ws2 = uuid.uuid4(), uuid.uuid4()
    ch1a, ch1b = uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add_all(
            [
                Workspace(id=ws1, slug=f"bind1-{ws1.hex[:8]}", name="Bind WS1"),
                Workspace(id=ws2, slug=f"bind2-{ws2.hex[:8]}", name="Bind WS2"),
            ]
        )
        session.flush()
        session.add_all(
            [
                Channel(id=ch1a, workspace_id=ws1, slug="ch-a", name="Channel A"),
                Channel(id=ch1b, workspace_id=ws1, slug="ch-b", name="Channel B"),
            ]
        )

    run1 = runs.create_run(workspace_id=ws1, channel_id=ch1a, engine_type="FICTION", actor="sched")
    run1_id = run1.production_run_id
    valid_pkg = _sample_package(ws1, ch1a, engine_type="FICTION", title="Authoritative Package")
    runs.transition_run(
        workspace_id=ws1,
        production_run_id=run1_id,
        target_status=ProductionRunStatus.SCRIPTING,
        actor="engine",
        production_package=valid_pkg.model_dump(mode="json"),
    )

    def _lease(ws_id: uuid.UUID, r_id: uuid.UUID, pkg: ProductionPackageV1 | None) -> LeasedJob:
        return LeasedJob(
            job_id=uuid.uuid4(),
            workspace_id=ws_id,
            production_run_id=r_id,
            job_type=RENDER_SHORT_JOB_TYPE,
            payload={"production_package": pkg.model_dump(mode="json")} if pkg else {},
            fencing_token=1,
            attempt_count=1,
            lease_expires_at=datetime.now(UTC) + timedelta(seconds=120),
        )

    loaded = worker._load_package_for_job(_lease(ws1, run1_id, valid_pkg))
    assert loaded.canonical_sha256() == valid_pkg.canonical_sha256()

    with pytest.raises(ValidationGateError, match="not found in workspace"):
        worker._load_package_for_job(_lease(ws1, uuid.uuid4(), valid_pkg))

    conflicting_pkg = _sample_package(ws1, ch1a, engine_type="FICTION", title="Tampered Payload")
    with pytest.raises(SecurityViolationError, match="Conflicting ProductionPackageV1 digest"):
        worker._load_package_for_job(_lease(ws1, run1_id, conflicting_pkg))

    run_unpersisted = runs.create_run(
        workspace_id=ws1, channel_id=ch1a, engine_type="FICTION", actor="sched"
    ).production_run_id

    cross_ws_pkg = _sample_package(ws2, ch1a, engine_type="FICTION")
    with pytest.raises(SecurityViolationError, match="Cross-workspace"):
        worker._load_package_for_job(_lease(ws1, run_unpersisted, cross_ws_pkg))

    wrong_channel_pkg = _sample_package(ws1, ch1b, engine_type="FICTION")
    with pytest.raises(SecurityViolationError, match="channel mismatch"):
        worker._load_package_for_job(_lease(ws1, run_unpersisted, wrong_channel_pkg))

    wrong_engine_pkg = _sample_package(ws1, ch1a, engine_type="TREND")
    with pytest.raises(ValidationGateError, match="engine_type mismatch"):
        worker._load_package_for_job(_lease(ws1, run_unpersisted, wrong_engine_pkg))


def test_admin_provider_policy_persists_audits_and_blocks_disallowed_worker_provider(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = _make_silo_adapter()
    storage.ensure_bucket()
    wid, token = _seed_worker(pg_session_factory)
    runs = ProductionRunLifecycleService(pg_session_factory)
    policy_svc = ProviderPolicyService(pg_session_factory, authorized_admins={"owner"})

    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"pol-{ws_id.hex[:8]}", name="Policy WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="ai-only", name="AI Only"))

    ai_only_policy = ProviderPolicy(
        visual_mode="LOCAL_AI_KEYFRAME",
        allowed_visual_providers=("sd_cpp", "muapi"),
        primary_keyframe_provider="sd_cpp",
        allowed_tts_providers=("voicestudio",),
        primary_tts_provider="voicestudio",
    )

    # Unauthorized actor blocked fail-closed
    with pytest.raises(SecurityViolationError, match="not authorized"):
        policy_svc.set_channel_policy(
            workspace_id=ws_id,
            channel_id=ch_id,
            policy=ai_only_policy,
            actor="intruder",
        )

    saved = policy_svc.set_channel_policy(
        workspace_id=ws_id,
        channel_id=ch_id,
        policy=ai_only_policy,
        actor="owner",
        reason="Lock channel to Open-Generative-AI sd_cpp + MuAPI",
    )
    loaded = policy_svc.get_channel_policy(workspace_id=ws_id, channel_id=ch_id)
    assert loaded.canonical_sha256() == saved.canonical_sha256()

    with session_scope(pg_session_factory) as session:
        audits = list(
            session.scalars(
                select(AuditEvent).where(
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.event_type == "PROVIDER_POLICY_UPDATED",
                )
            )
        )
    assert len(audits) == 1

    # Worker configured with disallowed provider (`pexels`) MUST fail closed on admission
    run_id = runs.create_run(
        workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION", actor="sched"
    ).production_run_id
    pkg = _sample_package(ws_id, ch_id, title="Admin Policy Enforced")
    pexels_worker = _make_worker(
        pg_session_factory,
        storage,
        worker_id=wid,
        bearer_token=token,
        scratch_dir=tmp_path / "pol_scratch",
        active_visual_provider="pexels",
    )
    leased = LeasedJob(
        job_id=uuid.uuid4(),
        workspace_id=ws_id,
        production_run_id=run_id,
        job_type=RENDER_SHORT_JOB_TYPE,
        payload={"production_package": pkg.model_dump(mode="json")},
        fencing_token=1,
        attempt_count=1,
        lease_expires_at=datetime.now(UTC) + timedelta(seconds=120),
    )
    with pytest.raises(SecurityViolationError, match="blocked by Admin ProviderPolicy"):
        pexels_worker._load_package_for_job(leased)


def test_cooperative_cancellation_during_ffmpeg_and_racing_with_commit(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = _make_silo_adapter()
    storage.ensure_bucket()
    wid, token = _seed_worker(pg_session_factory)
    queue = PostgresJobQueue(pg_session_factory)
    runs = ProductionRunLifecycleService(pg_session_factory)

    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"canc-{ws_id.hex[:8]}", name="Cancel WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    run_a = runs.create_run(
        workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION", actor="sched"
    ).production_run_id
    pkg_a = _sample_package(ws_id, ch_id, title="Cancel During FFmpeg")
    job_a_id = queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run_a,
        job_type=RENDER_SHORT_JOB_TYPE,
        idempotency_key=f"cancel-mid-ffmpeg-{run_a.hex}",
        payload={"production_package": pkg_a.model_dump(mode="json")},
        required_capabilities=["ffmpeg_cpu"],
    )
    leased_a = queue.claim_next_job(worker_id=wid, lease_seconds=120)
    assert leased_a is not None and leased_a.job_id == job_a_id

    cancel_token_a = CancellationToken()

    class _CancelOnRenderFFmpeg(FFmpegRenderer):
        def render(self, **kwargs: Any) -> Any:
            queue.cancel_job(workspace_id=ws_id, job_id=job_a_id, reason="operator mid-render stop")

            def _fire() -> None:
                threading.Event().wait(0.15)
                cancel_token_a.cancel("operator mid-render stop")

            threading.Thread(target=_fire, daemon=True).start()
            return super().render(**kwargs)

    pipe_a = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=SyntheticVisualAdapter(),
        bgm=SyntheticBGMAdapter(),
        storage=storage,
        renderer=_CancelOnRenderFFmpeg(),
        allow_placeholder_visuals=True,
        platform_git_sha="phase4b1-cancel",
    )
    scratch_a = tmp_path / "scratch_a"
    worker_a = _make_worker(
        pg_session_factory,
        storage,
        worker_id=wid,
        bearer_token=token,
        scratch_dir=scratch_a,
        pipeline=pipe_a,
        heartbeat_interval_seconds=60.0,
    )
    outcome_a = worker_a.execute_leased_job(leased_a, cancellation_token=cancel_token_a)
    assert outcome_a.outcome == "CANCELLED"
    assert list(scratch_a.iterdir()) == []

    with session_scope(pg_session_factory) as session:
        job_a_row = session.get(Job, job_a_id)
        arts_a = list(session.scalars(select(Artifact).where(Artifact.production_run_id == run_a)))
        assert job_a_row is not None and job_a_row.status == JobStatus.CANCELLED.value
        assert arts_a == []

    run_b = runs.create_run(
        workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION", actor="sched"
    ).production_run_id
    pkg_b = _sample_package(ws_id, ch_id, title="Cancel Before Commit")
    job_b_id = queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run_b,
        job_type=RENDER_SHORT_JOB_TYPE,
        idempotency_key=f"cancel-pre-commit-{run_b.hex}",
        payload={"production_package": pkg_b.model_dump(mode="json")},
        required_capabilities=["ffmpeg_cpu"],
    )
    leased_b = queue.claim_next_job(worker_id=wid, lease_seconds=120)
    assert leased_b is not None and leased_b.job_id == job_b_id

    class _CancelRightAfterPipeline(MediaProductionPipeline):
        def produce_package(self, **kwargs: Any) -> Any:
            res = super().produce_package(**kwargs)
            queue.cancel_job(workspace_id=ws_id, job_id=job_b_id, reason="cancel racing commit")
            return res

    pipe_b = _CancelRightAfterPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=SyntheticVisualAdapter(),
        bgm=SyntheticBGMAdapter(),
        storage=storage,
        allow_placeholder_visuals=True,
        platform_git_sha="phase4b1-race",
    )
    scratch_b = tmp_path / "scratch_b"
    worker_b = _make_worker(
        pg_session_factory,
        storage,
        worker_id=wid,
        bearer_token=token,
        scratch_dir=scratch_b,
        pipeline=pipe_b,
        heartbeat_interval_seconds=60.0,
    )
    outcome_b = worker_b.execute_leased_job(leased_b)
    assert outcome_b.outcome == "CANCELLED"
    assert list(scratch_b.iterdir()) == []

    with session_scope(pg_session_factory) as session:
        job_b_row = session.get(Job, job_b_id)
        arts_b = list(session.scalars(select(Artifact).where(Artifact.production_run_id == run_b)))
        assert job_b_row is not None and job_b_row.status == JobStatus.CANCELLED.value
        assert arts_b == []


def test_storage_orphan_gc_preserves_shared_and_active_objects_and_cleans_orphans(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    storage = _make_silo_adapter()
    storage.ensure_bucket()
    wid, token = _seed_worker(pg_session_factory)
    queue = PostgresJobQueue(pg_session_factory)
    runs = ProductionRunLifecycleService(pg_session_factory)
    gc = ArtifactGarbageCollector(session_factory=pg_session_factory, storage=storage)

    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"gcws-{ws_id.hex[:8]}", name="GC WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    run1_id = runs.create_run(
        workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION", actor="sched"
    ).production_run_id
    pkg_shared = _sample_package(ws_id, ch_id, title="Committed Shared Run")
    queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run1_id,
        job_type=RENDER_SHORT_JOB_TYPE,
        idempotency_key=f"gc-run1-{run1_id.hex}",
        payload={"production_package": pkg_shared.model_dump(mode="json")},
        required_capabilities=["ffmpeg_cpu"],
    )
    worker = _make_worker(
        pg_session_factory,
        storage,
        worker_id=wid,
        bearer_token=token,
        scratch_dir=tmp_path / "gc_scratch",
    )
    out1 = worker.run_once()
    assert out1 is not None and out1.outcome == "SUCCEEDED"

    orphan_file = tmp_path / "orphan_unique.bin"
    orphan_file.write_bytes(b"failed-attempt-unique-orphan-bytes-" + uuid.uuid4().bytes)
    orphan_sha = hashlib.sha256(orphan_file.read_bytes()).hexdigest()
    orphan_key = build_content_addressed_key(
        workspace_id=ws_id,
        artifact_type="final_video",
        sha256_hash=orphan_sha,
        extension="mp4",
    )
    storage.upload_file_verified(orphan_file, orphan_key, content_type="video/mp4", immutable=True)
    assert storage.exists(orphan_key) is True

    run2_id = runs.create_run(
        workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION", actor="sched"
    ).production_run_id
    queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run2_id,
        job_type=RENDER_SHORT_JOB_TYPE,
        idempotency_key=f"gc-active-{run2_id.hex}",
        payload={"production_package": pkg_shared.model_dump(mode="json")},
        required_capabilities=["ffmpeg_cpu"],
    )
    active_lease = queue.claim_next_job(worker_id=wid, lease_seconds=120)
    assert active_lease is not None

    deferred = gc.sweep_workspace(workspace_id=ws_id, dry_run=False)
    assert deferred.skipped_active_jobs is True
    assert deferred.deleted_keys == ()
    assert storage.exists(orphan_key) is True

    queue.cancel_job(workspace_id=ws_id, job_id=active_lease.job_id, reason="done testing")
    queue.heartbeat_job(
        job_id=active_lease.job_id,
        worker_id=wid,
        fencing_token=active_lease.fencing_token,
    )

    dry = gc.sweep_workspace(workspace_id=ws_id, dry_run=True)
    assert orphan_key in dry.orphan_keys
    assert dry.deleted_keys == ()
    assert storage.exists(orphan_key) is True

    swept = gc.sweep_workspace(workspace_id=ws_id, dry_run=False)
    assert swept.skipped_active_jobs is False
    assert swept.deleted_keys == (orphan_key,)
    assert storage.exists(orphan_key) is False

    with session_scope(pg_session_factory) as session:
        ref_keys = gc.collect_referenced_keys_in_session(session, workspace_id=ws_id)
        gc_audits = list(
            session.scalars(
                select(AuditEvent).where(
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.event_type == "STORAGE_ORPHAN_GC",
                )
            )
        )
    assert len(ref_keys) >= 8
    for live_key in ref_keys:
        assert storage.exists(live_key) is True
    assert len(gc_audits) == 1

    repeat = gc.sweep_workspace(workspace_id=ws_id, dry_run=False)
    assert repeat.deleted_keys == ()
    assert repeat.orphan_keys == ()
