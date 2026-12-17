"""Phase 1 core relational models with composite workspace FKs, CHECK constraints, and indexes."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Declarative base for all platform SQLAlchemy models."""


class WorkerStatus(StrEnum):
    ONLINE = "ONLINE"
    DRAINING = "DRAINING"
    OFFLINE = "OFFLINE"
    QUARANTINED = "QUARANTINED"


class ProductionRunStatus(StrEnum):
    CREATED = "CREATED"
    SCRIPTING = "SCRIPTING"
    PRODUCING_ASSETS = "PRODUCING_ASSETS"
    RENDERING = "RENDERING"
    QA_CHECK = "QA_CHECK"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    PAUSED_BUDGET_LIMIT = "PAUSED_BUDGET_LIMIT"


class JobStatus(StrEnum):
    PENDING = "PENDING"
    LEASED = "LEASED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    QUARANTINED_DEAD_LETTER = "QUARANTINED_DEAD_LETTER"
    CANCELLED = "CANCELLED"


class ApprovalDecision(StrEnum):
    APPROVED = "APPROVED"
    REJECTED_SCRIPT = "REJECTED_SCRIPT"
    REJECTED_VISUALS = "REJECTED_VISUALS"
    REJECTED_AUDIO = "REJECTED_AUDIO"
    REJECTED_OTHER = "REJECTED_OTHER"


class UsageLedgerStatus(StrEnum):
    RESERVED = "RESERVED"
    SETTLED = "SETTLED"
    FAILED_ZERO_COST = "FAILED_ZERO_COST"
    TIMEOUT_UNRECONCILED = "TIMEOUT_UNRECONCILED"
    CANCELLED = "CANCELLED"


class Workspace(Base):
    """Tenant/organization boundary embedded from Migration 001 for composite FK & future RLS."""

    __tablename__ = "workspaces"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    daily_budget_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6),
        nullable=False,
        default=Decimal("0.000000"),
        server_default=text("0.000000"),
    )
    per_job_max_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6),
        nullable=False,
        default=Decimal("0.000000"),
        server_default=text("0.000000"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("slug", name="uq_workspaces_slug"),
        CheckConstraint("daily_budget_usd >= 0", name="ck_workspaces_daily_budget_nonneg"),
        CheckConstraint("per_job_max_cost_usd >= 0", name="ck_workspaces_per_job_max_nonneg"),
    )


class Channel(Base):
    """Independent publishing brand/channel configuration belonging to a workspace."""

    __tablename__ = "channels"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    engine_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="FICTION", server_default=text("'FICTION'")
    )
    config_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_channels_workspace_id_id"),
        UniqueConstraint("workspace_id", "slug", name="uq_channels_workspace_slug"),
        Index("ix_channels_workspace_id", "workspace_id"),
    )


class Worker(Base):
    """Registered worker process with detected hardware capabilities and lifecycle status."""

    __tablename__ = "workers"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    hostname: Mapped[str] = mapped_column(String(128), nullable=False)
    os_platform: Mapped[str] = mapped_column(String(64), nullable=False)
    app_version: Mapped[str] = mapped_column(String(32), nullable=False)
    protocol_version: Mapped[str] = mapped_column(
        String(16), nullable=False, default="1.0", server_default=text("'1.0'")
    )
    capabilities: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    hardware_specs: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=WorkerStatus.ONLINE.value,
        server_default=text("'ONLINE'"),
    )
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('ONLINE', 'DRAINING', 'OFFLINE', 'QUARANTINED')",
            name="ck_workers_status",
        ),
    )


class ProductionRun(Base):
    """Lifecycle record for a single end-to-end Short production cycle."""

    __tablename__ = "production_runs"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    engine_type: Mapped[str] = mapped_column(String(32), nullable=False)
    package_schema_version: Mapped[str] = mapped_column(
        String(16), nullable=False, default="1.0", server_default=text("'1.0'")
    )
    episode_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(
        String(48),
        nullable=False,
        default=ProductionRunStatus.CREATED.value,
        server_default=text("'CREATED'"),
    )
    production_package: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    qa_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    total_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6),
        nullable=False,
        default=Decimal("0.000000"),
        server_default=text("0.000000"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_production_runs_workspace_id_id"),
        ForeignKeyConstraint(
            ["workspace_id", "channel_id"],
            ["channels.workspace_id", "channels.id"],
            ondelete="CASCADE",
            name="fk_production_runs_channel_ws",
        ),
        CheckConstraint(
            "status IN ('CREATED', 'SCRIPTING', 'PRODUCING_ASSETS', 'RENDERING', 'QA_CHECK', "
            "'AWAITING_APPROVAL', 'APPROVED', 'PUBLISHED', 'FAILED', 'PAUSED_BUDGET_LIMIT')",
            name="ck_production_runs_status",
        ),
        CheckConstraint("total_cost_usd >= 0", name="ck_production_runs_total_cost_nonneg"),
        Index("ix_production_runs_workspace_id", "workspace_id"),
        Index("ix_production_runs_channel_id", "channel_id"),
    )


class Job(Base):
    """Transactional task claimed via FOR UPDATE SKIP LOCKED with DB-clock leases and fencing tokens."""

    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    production_run_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    required_capabilities: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=JobStatus.PENDING.value, server_default=text("'PENDING'")
    )
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    leased_by_worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workers.id", ondelete="SET NULL"), nullable=True
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fencing_token: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3, server_default=text("3"))
    checkpoint_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("workspace_id", "job_type", "idempotency_key", name="uq_jobs_ws_type_idempotency"),
        ForeignKeyConstraint(
            ["workspace_id", "production_run_id"],
            ["production_runs.workspace_id", "production_runs.id"],
            ondelete="CASCADE",
            name="fk_jobs_run_ws",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'LEASED', 'RUNNING', 'SUCCEEDED', "
            "'FAILED_RETRYABLE', 'QUARANTINED_DEAD_LETTER', 'CANCELLED')",
            name="ck_jobs_status",
        ),
        CheckConstraint("fencing_token >= 0", name="ck_jobs_fencing_token_nonneg"),
        CheckConstraint("attempt_count >= 0", name="ck_jobs_attempt_count_nonneg"),
        CheckConstraint("max_attempts >= 1", name="ck_jobs_max_attempts_pos"),
        Index("ix_jobs_workspace_id", "workspace_id"),
        Index("ix_jobs_production_run_id", "production_run_id"),
        Index(
            "idx_jobs_pending_claimable",
            "priority",
            "available_at",
            "created_at",
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index(
            "idx_jobs_active_leases",
            "lease_expires_at",
            postgresql_where=text("status IN ('LEASED', 'RUNNING')"),
        ),
        Index("idx_jobs_required_capabilities_gin", "required_capabilities", postgresql_using="gin"),
    )


class Artifact(Base):
    """Immutable SHA-256 content-addressed media artifact stored in MinIO/S3 or local dev store."""

    __tablename__ = "artifacts"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    production_run_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    artifact_type: Mapped[str] = mapped_column(String(48), nullable=False)
    storage_uri: Mapped[str] = mapped_column(String(512), nullable=False)
    sha256_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    provenance_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "production_run_id", "id", name="uq_artifacts_ws_run_id"),
        ForeignKeyConstraint(
            ["workspace_id", "production_run_id"],
            ["production_runs.workspace_id", "production_runs.id"],
            ondelete="CASCADE",
            name="fk_artifacts_run_ws",
        ),
        CheckConstraint("byte_size >= 0", name="ck_artifacts_byte_size_nonneg"),
        Index("ix_artifacts_workspace_id", "workspace_id"),
        Index("ix_artifacts_production_run_id", "production_run_id"),
        Index("ix_artifacts_ws_sha256", "workspace_id", "sha256_hash"),
    )


class ApprovalRecord(Base):
    """Signed human approval binding reviewer sign-off to MP4 SHA-256, metadata bundle, and HMAC."""

    __tablename__ = "approval_records"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    production_run_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    video_artifact_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    approved_video_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_bundle_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    approval_signature: Mapped[str] = mapped_column(String(64), nullable=False)
    signing_key_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default="primary", server_default=text("'primary'")
    )
    signature_version: Mapped[str] = mapped_column(
        String(16), nullable=False, default="v2", server_default=text("'v2'")
    )
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    reviewer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    review_duration_sec: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    signed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "production_run_id"],
            ["production_runs.workspace_id", "production_runs.id"],
            ondelete="CASCADE",
            name="fk_approval_records_run_ws",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "production_run_id", "video_artifact_id"],
            ["artifacts.workspace_id", "artifacts.production_run_id", "artifacts.id"],
            ondelete="RESTRICT",
            name="fk_approval_records_artifact_ws_run",
        ),
        CheckConstraint(
            "decision IN ('APPROVED', 'REJECTED_SCRIPT', 'REJECTED_VISUALS', "
            "'REJECTED_AUDIO', 'REJECTED_OTHER')",
            name="ck_approval_records_decision",
        ),
        CheckConstraint("review_duration_sec >= 0", name="ck_approval_records_duration_nonneg"),
        CheckConstraint(
            "signature_version IN ('v1', 'v2')",
            name="ck_approval_records_sig_version",
        ),
        Index("ix_approval_records_workspace_id", "workspace_id"),
        Index("ix_approval_records_production_run_id", "production_run_id"),
        Index(
            "uq_approval_active_per_run",
            "production_run_id",
            unique=True,
            postgresql_where=text("invalidated_at IS NULL AND decision = 'APPROVED'"),
        ),
    )


class ModelUsageLedger(Base):
    """Immutable two-phase accounting ledger (RESERVED -> SETTLED) for hard budget enforcement."""

    __tablename__ = "model_usage_ledger"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    production_run_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    is_paid_tier: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    prompt_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    reserved_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6),
        nullable=False,
        default=Decimal("0.000000"),
        server_default=text("0.000000"),
    )
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6),
        nullable=False,
        default=Decimal("0.000000"),
        server_default=text("0.000000"),
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "production_run_id"],
            ["production_runs.workspace_id", "production_runs.id"],
            ondelete="RESTRICT",
            name="fk_usage_ledger_run_ws",
        ),
        CheckConstraint("reserved_cost_usd >= 0", name="ck_usage_ledger_reserved_nonneg"),
        CheckConstraint("cost_usd >= 0", name="ck_usage_ledger_cost_nonneg"),
        CheckConstraint(
            "status IN ('RESERVED', 'SETTLED', 'FAILED_ZERO_COST', 'TIMEOUT_UNRECONCILED', 'CANCELLED')",
            name="ck_usage_ledger_status",
        ),
        Index("ix_model_usage_ledger_workspace_id", "workspace_id"),
        Index("ix_model_usage_ledger_created_at", "created_at"),
        Index("ix_model_usage_ledger_ws_created", "workspace_id", "created_at"),
    )


class AuditEvent(Base):
    """Append-only security and operational audit trail."""

    __tablename__ = "audit_events"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(128), nullable=False)
    details_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_audit_events_workspace_id", "workspace_id"),
        Index("ix_audit_events_event_type", "event_type"),
    )
