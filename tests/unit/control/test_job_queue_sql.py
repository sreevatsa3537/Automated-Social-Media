"""Unit tests for PostgreSQL queue SQL compilation, schema constraints, and v1 contracts."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from media_platform.contracts import (
    AssetInputRecord,
    AssetManifestV1,
    AudioMixDirective,
    ProductionPackageV1,
    PublishMetadata,
    RenderSpec,
    SceneDirective,
)
from media_platform.control.job_queue import build_claim_next_job_query
from media_platform.db.models.core import Base, JobStatus


def test_claim_query_compiles_for_update_skip_locked_backoff_and_priority() -> None:
    stmt = build_claim_next_job_query(["kokoro_onnx", "ffmpeg_qsv", "ffmpeg_qsv"])
    compiled = str(stmt.compile(dialect=postgresql.dialect()))

    assert "FOR UPDATE SKIP LOCKED" in compiled
    assert "jobs.required_capabilities <@" in compiled
    assert "jobs.available_at <= clock_timestamp()" in compiled
    assert "jobs.cancelled_at IS NULL" in compiled
    assert "ORDER BY jobs.priority DESC, jobs.available_at ASC, jobs.created_at ASC" in compiled
    assert "LIMIT" in compiled


def test_core_metadata_contains_composite_fks_and_unique_constraints() -> None:
    expected_tables = {
        "workspaces",
        "channels",
        "workers",
        "production_runs",
        "jobs",
        "artifacts",
        "approval_records",
        "model_usage_ledger",
        "audit_events",
    }
    assert expected_tables.issubset(set(Base.metadata.tables.keys()))

    jobs_constraints = {c.name for c in Base.metadata.tables["jobs"].constraints}
    assert "uq_jobs_ws_type_idempotency" in jobs_constraints
    assert "fk_jobs_run_ws" in jobs_constraints

    approvals_constraints = {c.name for c in Base.metadata.tables["approval_records"].constraints}
    assert "fk_approval_records_run_ws" in approvals_constraints
    assert "fk_approval_records_artifact_ws_run" in approvals_constraints
    assert "ck_approval_records_sig_version" in approvals_constraints

    approvals_indexes = {idx.name for idx in Base.metadata.tables["approval_records"].indexes}
    assert "uq_approval_active_per_run" in approvals_indexes


def test_job_status_enum_includes_cancelled_and_dead_letter() -> None:
    assert JobStatus.PENDING.value == "PENDING"
    assert JobStatus.CANCELLED.value == "CANCELLED"
    assert JobStatus.QUARANTINED_DEAD_LETTER.value == "QUARANTINED_DEAD_LETTER"


def test_production_package_and_asset_manifest_v1_hashing_and_strictness() -> None:
    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    run_id = uuid.uuid4()
    art_id = uuid.uuid4()
    h64 = "a" * 64

    pkg = ProductionPackageV1(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="ep-001",
        hook_text="The voicemail arrived three minutes after the funeral ended.",
        scenes=(
            SceneDirective(
                scene_index=0,
                narration_text="Nobody else had the basement key.",
                visual_prompt="Dim hallway with cracked glass door, noir lighting",
            ),
        ),
        audio_mix=AudioMixDirective(voice_id="kokoro_af_heart"),
        publish_metadata=PublishMetadata(title="The Voicemail After Midnight"),
    )
    assert len(pkg.canonical_sha256()) == 64

    manifest = AssetManifestV1(
        workspace_id=ws_id,
        production_run_id=run_id,
        platform_git_sha="ddf27ae",
        production_package_sha256=pkg.canonical_sha256(),
        inputs=(
            AssetInputRecord(
                role="voice_tts",
                artifact_id=art_id,
                object_key=f"workspaces/{ws_id}/artifacts/tts/{h64[:2]}/{h64}.wav",
                sha256_hash=h64,
                source_provider="local_kokoro",
                model_id="kokoro-82m",
                params_hash=h64,
            ),
        ),
        render_spec=RenderSpec(
            ffmpeg_version="7.1",
            video_encoder="h264_qsv",
            filtergraph_sha256=h64,
        ),
        final_video_artifact_id=uuid.uuid4(),
        final_video_sha256=h64,
        qa_report_sha256=h64,
    )
    assert len(manifest.canonical_sha256()) == 64

    with pytest.raises(ValidationError):
        AudioMixDirective(voice_id="v1", subtitle_margin_v=100)  # Below 420 safe-zone floor
