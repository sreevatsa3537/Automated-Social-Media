"""Initial Phase 1 core tables with composite workspace FKs, CHECK constraints, and partial indexes.

Revision ID: 001_initial_core
Revises:
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "001_initial_core"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "workspaces",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column(
            "daily_budget_usd",
            sa.Numeric(10, 6),
            nullable=False,
            server_default=sa.text("0.000000"),
        ),
        sa.Column(
            "per_job_max_cost_usd",
            sa.Numeric(10, 6),
            nullable=False,
            server_default=sa.text("0.000000"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("slug", name="uq_workspaces_slug"),
        sa.CheckConstraint("daily_budget_usd >= 0", name="ck_workspaces_daily_budget_nonneg"),
        sa.CheckConstraint("per_job_max_cost_usd >= 0", name="ck_workspaces_per_job_max_nonneg"),
    )

    op.create_table(
        "channels",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column(
            "engine_type",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'FICTION'"),
        ),
        sa.Column(
            "config_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("workspace_id", "id", name="uq_channels_workspace_id_id"),
        sa.UniqueConstraint("workspace_id", "slug", name="uq_channels_workspace_slug"),
    )
    op.create_index("ix_channels_workspace_id", "channels", ["workspace_id"])

    op.create_table(
        "workers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("hostname", sa.String(length=128), nullable=False),
        sa.Column("os_platform", sa.String(length=64), nullable=False),
        sa.Column("app_version", sa.String(length=32), nullable=False),
        sa.Column(
            "protocol_version",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'1.0'"),
        ),
        sa.Column(
            "capabilities",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "hardware_specs",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'ONLINE'")),
        sa.Column("token_hash", sa.String(length=128), nullable=False),
        sa.Column(
            "last_heartbeat_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "status IN ('ONLINE', 'DRAINING', 'OFFLINE', 'QUARANTINED')",
            name="ck_workers_status",
        ),
    )

    op.create_table(
        "production_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("engine_type", sa.String(length=32), nullable=False),
        sa.Column(
            "package_schema_version",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'1.0'"),
        ),
        sa.Column("episode_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("status", sa.String(length=48), nullable=False, server_default=sa.text("'CREATED'")),
        sa.Column("production_package", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("qa_report", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "total_cost_usd",
            sa.Numeric(10, 6),
            nullable=False,
            server_default=sa.text("0.000000"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("workspace_id", "id", name="uq_production_runs_workspace_id_id"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "channel_id"],
            ["channels.workspace_id", "channels.id"],
            ondelete="CASCADE",
            name="fk_production_runs_channel_ws",
        ),
        sa.CheckConstraint(
            "status IN ('CREATED', 'SCRIPTING', 'PRODUCING_ASSETS', 'RENDERING', 'QA_CHECK', "
            "'AWAITING_APPROVAL', 'APPROVED', 'PUBLISHED', 'FAILED', 'PAUSED_BUDGET_LIMIT')",
            name="ck_production_runs_status",
        ),
        sa.CheckConstraint("total_cost_usd >= 0", name="ck_production_runs_total_cost_nonneg"),
    )
    op.create_index("ix_production_runs_workspace_id", "production_runs", ["workspace_id"])
    op.create_index("ix_production_runs_channel_id", "production_runs", ["channel_id"])

    op.execute(
        """
        CREATE OR REPLACE FUNCTION set_production_runs_updated_at()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = NOW();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_production_runs_updated_at
        BEFORE UPDATE ON production_runs
        FOR EACH ROW
        EXECUTE FUNCTION set_production_runs_updated_at();
        """
    )

    op.create_table(
        "jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("production_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_type", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column(
            "required_capabilities",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'PENDING'")),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column(
            "leased_by_worker_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fencing_token", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("checkpoint_state", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "workspace_id", "job_type", "idempotency_key", name="uq_jobs_ws_type_idempotency"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "production_run_id"],
            ["production_runs.workspace_id", "production_runs.id"],
            ondelete="CASCADE",
            name="fk_jobs_run_ws",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'LEASED', 'RUNNING', 'SUCCEEDED', "
            "'FAILED_RETRYABLE', 'QUARANTINED_DEAD_LETTER', 'CANCELLED')",
            name="ck_jobs_status",
        ),
        sa.CheckConstraint("fencing_token >= 0", name="ck_jobs_fencing_token_nonneg"),
        sa.CheckConstraint("attempt_count >= 0", name="ck_jobs_attempt_count_nonneg"),
        sa.CheckConstraint("max_attempts >= 1", name="ck_jobs_max_attempts_pos"),
    )
    op.create_index("ix_jobs_workspace_id", "jobs", ["workspace_id"])
    op.create_index("ix_jobs_production_run_id", "jobs", ["production_run_id"])
    op.create_index(
        "idx_jobs_pending_claimable",
        "jobs",
        ["priority", "available_at", "created_at"],
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(
        "idx_jobs_active_leases",
        "jobs",
        ["lease_expires_at"],
        postgresql_where=sa.text("status IN ('LEASED', 'RUNNING')"),
    )
    op.create_index(
        "idx_jobs_required_capabilities_gin",
        "jobs",
        ["required_capabilities"],
        postgresql_using="gin",
    )

    op.create_table(
        "artifacts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("production_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("artifact_type", sa.String(length=48), nullable=False),
        sa.Column("storage_uri", sa.String(length=512), nullable=False),
        sa.Column("sha256_hash", sa.String(length=64), nullable=False),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        sa.Column(
            "provenance_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("workspace_id", "production_run_id", "id", name="uq_artifacts_ws_run_id"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "production_run_id"],
            ["production_runs.workspace_id", "production_runs.id"],
            ondelete="CASCADE",
            name="fk_artifacts_run_ws",
        ),
        sa.CheckConstraint("byte_size >= 0", name="ck_artifacts_byte_size_nonneg"),
    )
    op.create_index("ix_artifacts_workspace_id", "artifacts", ["workspace_id"])
    op.create_index("ix_artifacts_production_run_id", "artifacts", ["production_run_id"])
    op.create_index("ix_artifacts_ws_sha256", "artifacts", ["workspace_id", "sha256_hash"])

    op.create_table(
        "approval_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("production_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("video_artifact_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("approved_video_sha256", sa.String(length=64), nullable=False),
        sa.Column("approved_bundle_sha256", sa.String(length=64), nullable=False),
        sa.Column("approval_signature", sa.String(length=64), nullable=False),
        sa.Column("decision", sa.String(length=32), nullable=False),
        sa.Column("reviewer_id", sa.String(length=128), nullable=False),
        sa.Column("review_duration_sec", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("signed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["workspace_id", "production_run_id"],
            ["production_runs.workspace_id", "production_runs.id"],
            ondelete="CASCADE",
            name="fk_approval_records_run_ws",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "production_run_id", "video_artifact_id"],
            ["artifacts.workspace_id", "artifacts.production_run_id", "artifacts.id"],
            ondelete="RESTRICT",
            name="fk_approval_records_artifact_ws_run",
        ),
        sa.CheckConstraint(
            "decision IN ('APPROVED', 'REJECTED_SCRIPT', 'REJECTED_VISUALS', "
            "'REJECTED_AUDIO', 'REJECTED_OTHER')",
            name="ck_approval_records_decision",
        ),
        sa.CheckConstraint("review_duration_sec >= 0", name="ck_approval_records_duration_nonneg"),
    )
    op.create_index("ix_approval_records_workspace_id", "approval_records", ["workspace_id"])
    op.create_index("ix_approval_records_production_run_id", "approval_records", ["production_run_id"])
    op.create_index(
        "uq_approval_active_per_run",
        "approval_records",
        ["production_run_id"],
        unique=True,
        postgresql_where=sa.text("invalidated_at IS NULL AND decision = 'APPROVED'"),
    )

    op.create_table(
        "model_usage_ledger",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("production_run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("is_paid_tier", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("prompt_hash", sa.String(length=64), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "reserved_cost_usd",
            sa.Numeric(10, 6),
            nullable=False,
            server_default=sa.text("0.000000"),
        ),
        sa.Column(
            "cost_usd",
            sa.Numeric(10, 6),
            nullable=False,
            server_default=sa.text("0.000000"),
        ),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["workspace_id", "production_run_id"],
            ["production_runs.workspace_id", "production_runs.id"],
            ondelete="RESTRICT",
            name="fk_usage_ledger_run_ws",
        ),
        sa.CheckConstraint("reserved_cost_usd >= 0", name="ck_usage_ledger_reserved_nonneg"),
        sa.CheckConstraint("cost_usd >= 0", name="ck_usage_ledger_cost_nonneg"),
        sa.CheckConstraint(
            "status IN ('RESERVED', 'SETTLED', 'FAILED_ZERO_COST', 'TIMEOUT_UNRECONCILED', 'CANCELLED')",
            name="ck_usage_ledger_status",
        ),
    )
    op.create_index("ix_model_usage_ledger_workspace_id", "model_usage_ledger", ["workspace_id"])
    op.create_index("ix_model_usage_ledger_created_at", "model_usage_ledger", ["created_at"])
    op.create_index("ix_model_usage_ledger_ws_created", "model_usage_ledger", ["workspace_id", "created_at"])

    op.create_table(
        "audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("resource_type", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column(
            "details_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_audit_events_workspace_id", "audit_events", ["workspace_id"])
    op.create_index("ix_audit_events_event_type", "audit_events", ["event_type"])


def downgrade() -> None:
    op.drop_table("audit_events")
    op.drop_table("model_usage_ledger")
    op.drop_table("approval_records")
    op.drop_table("artifacts")
    op.drop_table("jobs")
    op.execute("DROP TRIGGER IF EXISTS trg_production_runs_updated_at ON production_runs;")
    op.execute("DROP FUNCTION IF EXISTS set_production_runs_updated_at();")
    op.drop_table("production_runs")
    op.drop_table("workers")
    op.drop_table("channels")
    op.drop_table("workspaces")
