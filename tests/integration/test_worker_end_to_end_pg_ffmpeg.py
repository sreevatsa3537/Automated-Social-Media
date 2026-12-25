"""End-to-end PostgreSQL 16 + S3/Silo + FFmpeg integration tests for MediaRenderWorker."""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select, text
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
from media_platform.control.approvals import ApprovalService, PublishBundle
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.runs import ProductionRunLifecycleService
from media_platform.control.workers import WorkerRegistryService
from media_platform.db.models.core import (
    ApprovalDecision,
    Artifact,
    Channel,
    Job,
    JobStatus,
    ProductionRun,
    ProductionRunStatus,
    Workspace,
)
from media_platform.db.session import session_scope
from media_platform.production import MediaProductionPipeline
from media_platform.worker import RENDER_SHORT_JOB_TYPE, MediaRenderWorker

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with Postgres 16, S3/Silo, and FFmpeg running.",
    ),
]

_APPROVAL_KEY = "k9Xm2Qp7Rv4Wz8Nt1Yb5Hc3Df6Gj0Ls9Ae2Ui4Ox"


def _make_silo_adapter() -> S3MinioStorageAdapter:
    return S3MinioStorageAdapter(
        endpoint_url=os.environ.get("S3_ENDPOINT_URL", "http://127.0.0.1:9000"),
        region=os.environ.get("S3_REGION", "us-east-1"),
        bucket=os.environ.get("S3_BUCKET", "media-artifacts"),
        access_key_id=os.environ.get("S3_ACCESS_KEY_ID", "minioadmin"),
        secret_access_key=os.environ.get("S3_SECRET_ACCESS_KEY", "minioadmin_change_me"),
    )


def _sample_package(ws_id: uuid.UUID, ch_id: uuid.UUID) -> ProductionPackageV1:
    return ProductionPackageV1(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="worker-e2e:ep-001",
        hook_text="The cellar line recorded footsteps inside my locked apartment.",
        scenes=(
            SceneDirective(
                scene_index=0,
                narration_text="The cellar line recorded footsteps inside my locked apartment.",
                visual_prompt="Dim hallway with blinking red voicemail light",
                camera_motion="zoom_in",
                transition_in="cut",
                min_duration_sec=2.2,
            ),
            SceneDirective(
                scene_index=1,
                narration_text="Brass filings sat beneath the deadbolt, and the latch turned.",
                visual_prompt="Flashlight beam across brass dust beside iron latch",
                camera_motion="pan_right",
                transition_in="fade",
                min_duration_sec=2.2,
            ),
        ),
        audio_mix=AudioMixDirective(
            voice_id="kokoro_af_heart",
            bgm_mood="dark_tension",
            target_lufs=-14.0,
            subtitle_margin_v=440,
        ),
        publish_metadata=PublishMetadata(
            title="The Cellar Line - Ep 1",
            description="End-to-end Phase 4B worker render test.",
            tags=("thriller", "shorts"),
        ),
    )


def test_worker_end_to_end_render_s3_commit_cleanup_and_approval_handoff(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    assert shutil.which("ffmpeg") is not None
    assert shutil.which("ffprobe") is not None

    storage = _make_silo_adapter()
    storage.ensure_bucket()

    registry = WorkerRegistryService(pg_session_factory)
    queue = PostgresJobQueue(pg_session_factory)
    approvals = ApprovalService(signing_key=_APPROVAL_KEY, authorized_reviewers={"owner"})
    runs = ProductionRunLifecycleService(pg_session_factory, approval_service=approvals)

    # 1. Register worker with initial empty capabilities, probe host, promote verified ffmpeg_cpu
    reg = registry.register_worker(
        hostname="ci-render-worker",
        os_platform="linux",
        app_version="0.1.0",
        capabilities=[],
        actor="operator",
    )
    wid = reg.worker.worker_id

    pipeline = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=SyntheticVisualAdapter(),
        bgm=SyntheticBGMAdapter(),
        storage=storage,
        platform_git_sha="phase4b-ci",
    )
    scratch_root = tmp_path / "worker_scratch"
    worker = MediaRenderWorker(
        worker_id=wid,
        bearer_token=reg.bearer_token,
        session_factory=pg_session_factory,
        job_queue=queue,
        worker_registry=registry,
        run_lifecycle=runs,
        pipeline=pipeline,
        scratch_dir=scratch_root,
        lease_seconds=180,
        min_free_disk_gb=0.1,
        prefer_qsv=False,
    )

    probe = worker.report_hardware_probe()
    assert "ffmpeg_cpu" in probe.declared_capabilities

    # Unverified declared capability cannot claim ffmpeg_cpu job until Control Plane promotes it
    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"w4b-{ws_id.hex[:8]}", name="Worker E2E WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    run_snap = runs.create_run(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        actor="scheduler",
    )
    run_id = run_snap.production_run_id
    pkg = _sample_package(ws_id, ch_id)
    runs.transition_run(
        workspace_id=ws_id,
        production_run_id=run_id,
        target_status=ProductionRunStatus.SCRIPTING,
        actor="fiction_engine",
        production_package=pkg.model_dump(mode="json"),
    )

    job_id = queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run_id,
        job_type=RENDER_SHORT_JOB_TYPE,
        idempotency_key=f"render-{run_id.hex}",
        payload={"production_package": pkg.model_dump(mode="json")},
        required_capabilities=["ffmpeg_cpu"],
    )

    # Worker has not been promoted yet -> cannot claim
    assert worker.run_once() is None

    # Control Plane verifies probe and grants ffmpeg_cpu -> worker claims, renders, uploads, commits
    registry.update_capabilities(worker_id=wid, capabilities=["ffmpeg_cpu"], actor="operator")
    outcome = worker.run_once()
    assert outcome is not None
    assert outcome.outcome == "SUCCEEDED"
    assert outcome.job_id == job_id
    assert outcome.final_video_artifact_id is not None
    assert outcome.final_video_sha256 is not None

    # Scratch attempt directory MUST be cleaned up after completion
    assert list(scratch_root.iterdir()) == []

    # Verify PostgreSQL state: Job SUCCEEDED, ProductionRun AWAITING_APPROVAL, 3 Artifacts stored
    with session_scope(pg_session_factory) as session:
        job_row = session.get(Job, job_id)
        run_row = session.get(ProductionRun, run_id)
        artifacts = list(
            session.scalars(select(Artifact).where(Artifact.production_run_id == run_id))
        )
        assert job_row is not None and job_row.status == JobStatus.SUCCEEDED.value
        assert run_row is not None and run_row.status == ProductionRunStatus.AWAITING_APPROVAL.value
        assert run_row.qa_report is not None and run_row.qa_report.get("passed") is True
        artifact_types = {a.artifact_type for a in artifacts}
        assert artifact_types == {"final_video", "asset_manifest", "qa_report"}

        video_artifact = next(a for a in artifacts if a.artifact_type == "final_video")
        assert video_artifact.id == outcome.final_video_artifact_id
        assert video_artifact.sha256_hash == outcome.final_video_sha256
        video_key = str(video_artifact.provenance_metadata["object_key"])
        assert storage.exists(video_key)

    # Verify seamless handoff into Phase 5 cryptographic approval flow
    bundle = PublishBundle(
        workspace_id=ws_id,
        channel_id=ch_id,
        production_run_id=run_id,
        video_artifact_id=outcome.final_video_artifact_id,
        video_sha256=outcome.final_video_sha256,
        title=pkg.publish_metadata.title,
        description=pkg.publish_metadata.description,
        tags=pkg.publish_metadata.tags,
        contains_synthetic_media=pkg.publish_metadata.contains_synthetic_media,
    )
    with session_scope(pg_session_factory) as session:
        approvals.record_decision_in_session(
            session,
            bundle=bundle,
            decision=ApprovalDecision.APPROVED,
            reviewer_id="owner",
        )
        approved = runs.transition_run_in_session(
            session,
            workspace_id=ws_id,
            production_run_id=run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=bundle,
        )
        assert approved.status == ProductionRunStatus.APPROVED


def test_worker_stale_lease_rolls_back_artifacts_and_cleans_scratch(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """If a worker's lease expires mid-render, commit MUST roll back all DB artifacts."""
    storage = _make_silo_adapter()
    storage.ensure_bucket()

    registry = WorkerRegistryService(pg_session_factory)
    queue = PostgresJobQueue(pg_session_factory)
    runs = ProductionRunLifecycleService(pg_session_factory)

    reg = registry.register_worker(
        hostname="stale-render-worker",
        os_platform="linux",
        app_version="0.1.0",
        capabilities=["ffmpeg_cpu"],
        actor="operator",
    )
    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"wstale-{ws_id.hex[:8]}", name="Stale WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    run_id = runs.create_run(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        actor="scheduler",
    ).production_run_id
    pkg = _sample_package(ws_id, ch_id)
    job_id = queue.enqueue_job(
        workspace_id=ws_id,
        production_run_id=run_id,
        job_type=RENDER_SHORT_JOB_TYPE,
        idempotency_key=f"stale-{run_id.hex}",
        payload={"production_package": pkg.model_dump(mode="json")},
        required_capabilities=["ffmpeg_cpu"],
    )

    leased = queue.claim_next_job(worker_id=reg.worker.worker_id, lease_seconds=60)
    assert leased is not None and leased.job_id == job_id

    # Expire the lease in PostgreSQL before the worker attempts to execute/commit
    with session_scope(pg_session_factory) as session:
        session.execute(
            text("UPDATE jobs SET lease_expires_at = NOW() - interval '10 seconds' WHERE id = :j"),
            {"j": job_id},
        )

    pipeline = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=SyntheticVisualAdapter(),
        bgm=SyntheticBGMAdapter(),
        storage=storage,
        platform_git_sha="phase4b-stale",
    )
    scratch_root = tmp_path / "stale_scratch"
    worker = MediaRenderWorker(
        worker_id=reg.worker.worker_id,
        bearer_token=reg.bearer_token,
        session_factory=pg_session_factory,
        job_queue=queue,
        worker_registry=registry,
        run_lifecycle=runs,
        pipeline=pipeline,
        scratch_dir=scratch_root,
        lease_seconds=60,
        heartbeat_interval_seconds=60.0,
        min_free_disk_gb=0.1,
        prefer_qsv=False,
    )

    outcome = worker.execute_leased_job(leased)
    assert outcome.outcome == "LEASE_LOST"
    assert list(scratch_root.iterdir()) == []

    # Zero Artifact rows committed and run did NOT advance to AWAITING_APPROVAL
    with session_scope(pg_session_factory) as session:
        artifacts = list(
            session.scalars(select(Artifact).where(Artifact.production_run_id == run_id))
        )
        run_row = session.get(ProductionRun, run_id)
        assert artifacts == []
        assert run_row is not None
        assert run_row.status != ProductionRunStatus.AWAITING_APPROVAL.value
