"""Unit tests verifying PostgreSQL SKIP LOCKED SQL compilation and core schema contracts."""

from __future__ import annotations

from sqlalchemy.dialects import postgresql

from media_platform.control.job_queue import build_claim_next_job_query
from media_platform.db.models.core import Base, JobStatus


def test_claim_query_compiles_for_update_skip_locked_and_jsonb_containment() -> None:
    stmt = build_claim_next_job_query(["kokoro_onnx", "ffmpeg_qsv", "ffmpeg_qsv"])
    compiled = str(stmt.compile(dialect=postgresql.dialect()))

    assert "FOR UPDATE SKIP LOCKED" in compiled
    assert "jobs.required_capabilities <@" in compiled
    assert "ORDER BY jobs.created_at ASC" in compiled
    assert "LIMIT" in compiled


def test_core_metadata_contains_all_phase_1_tables() -> None:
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


def test_job_status_enum_values_are_stable() -> None:
    assert JobStatus.PENDING.value == "PENDING"
    assert JobStatus.QUARANTINED_DEAD_LETTER.value == "QUARANTINED_DEAD_LETTER"
