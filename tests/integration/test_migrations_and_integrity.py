"""Integration tests verifying Alembic schema parity and composite workspace FK isolation."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from media_platform.db.models.core import (
    ApprovalDecision,
    ApprovalRecord,
    Artifact,
    Base,
    Channel,
    Job,
    ModelUsageLedger,
    ProductionRun,
    UsageLedgerStatus,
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


def test_alembic_schema_has_no_structural_drift_from_orm(pg_engine: Engine) -> None:
    with pg_engine.connect() as conn:
        mc = MigrationContext.configure(conn)
        diffs = compare_metadata(mc, Base.metadata)

    # Filter only PostgreSQL partial-index predicate formatting quirks if any; fail on any real drift.
    structural_diffs = [
        d
        for d in diffs
        if not (
            isinstance(d, tuple) and d[0] in {"add_index", "remove_index"} and "idx_jobs_" in str(d)
        )
    ]
    assert structural_diffs == [], (
        f"Schema drift detected between migrations and ORM: {structural_diffs}"
    )


def test_composite_fks_block_cross_workspace_and_cross_run_references(
    pg_session_factory: sessionmaker[Session],
) -> None:
    ws1, ws2 = uuid.uuid4(), uuid.uuid4()
    ch1, ch2 = uuid.uuid4(), uuid.uuid4()
    run1, run2 = uuid.uuid4(), uuid.uuid4()
    art1, art2 = uuid.uuid4(), uuid.uuid4()

    with session_scope(pg_session_factory) as session:
        session.add_all(
            [
                Workspace(id=ws1, slug="ws-one", name="WS One"),
                Workspace(id=ws2, slug="ws-two", name="WS Two"),
            ]
        )
        session.flush()
        session.add_all(
            [
                Channel(id=ch1, workspace_id=ws1, slug="ch-one", name="Ch One"),
                Channel(id=ch2, workspace_id=ws2, slug="ch-two", name="Ch Two"),
            ]
        )
        session.flush()
        session.add_all(
            [
                ProductionRun(id=run1, workspace_id=ws1, channel_id=ch1, engine_type="FICTION"),
                ProductionRun(id=run2, workspace_id=ws1, channel_id=ch1, engine_type="FICTION"),
            ]
        )
        session.flush()
        session.add_all(
            [
                Artifact(
                    id=art1,
                    workspace_id=ws1,
                    production_run_id=run1,
                    artifact_type="final_video",
                    storage_uri="s3://b/k1",
                    sha256_hash="a" * 64,
                    byte_size=1024,
                ),
                Artifact(
                    id=art2,
                    workspace_id=ws1,
                    production_run_id=run2,
                    artifact_type="final_video",
                    storage_uri="s3://b/k2",
                    sha256_hash="b" * 64,
                    byte_size=1024,
                ),
            ]
        )

    # 1. ProductionRun in ws2 cannot reference Channel in ws1
    with pytest.raises(IntegrityError), session_scope(pg_session_factory) as session:
        session.add(ProductionRun(workspace_id=ws2, channel_id=ch1, engine_type="FICTION"))

    # 2. Job in ws2 cannot reference ProductionRun in ws1
    with pytest.raises(IntegrityError), session_scope(pg_session_factory) as session:
        session.add(
            Job(
                workspace_id=ws2,
                production_run_id=run1,
                job_type="RENDER",
                idempotency_key="bad-job",
            )
        )

    # 3. ApprovalRecord for run1 cannot reference Artifact from run2
    with pytest.raises(IntegrityError), session_scope(pg_session_factory) as session:
        session.add(
            ApprovalRecord(
                workspace_id=ws1,
                production_run_id=run1,
                video_artifact_id=art2,
                approved_video_sha256="b" * 64,
                approved_bundle_sha256="c" * 64,
                approval_signature="d" * 64,
                decision=ApprovalDecision.APPROVED.value,
                reviewer_id="owner",
                signed_at=datetime.now(UTC),
            )
        )

    # 4. Duplicate active APPROVED rows for the same production_run_id are blocked
    with session_scope(pg_session_factory) as session:
        session.add(
            ApprovalRecord(
                workspace_id=ws1,
                production_run_id=run1,
                video_artifact_id=art1,
                approved_video_sha256="a" * 64,
                approved_bundle_sha256="c" * 64,
                approval_signature="d" * 64,
                decision=ApprovalDecision.APPROVED.value,
                reviewer_id="owner",
                signed_at=datetime.now(UTC),
            )
        )

    with pytest.raises(IntegrityError), session_scope(pg_session_factory) as session:
        session.add(
            ApprovalRecord(
                workspace_id=ws1,
                production_run_id=run1,
                video_artifact_id=art1,
                approved_video_sha256="a" * 64,
                approved_bundle_sha256="c" * 64,
                approval_signature="e" * 64,
                decision=ApprovalDecision.APPROVED.value,
                reviewer_id="owner",
                signed_at=datetime.now(UTC),
            )
        )

    # 5. ModelUsageLedger in ws2 cannot reference ProductionRun in ws1 or negative cost
    with pytest.raises(IntegrityError), session_scope(pg_session_factory) as session:
        session.add(
            ModelUsageLedger(
                workspace_id=ws2,
                production_run_id=run1,
                provider="gemini",
                model_name="gemini-flash",
                prompt_hash="f" * 64,
                status=UsageLedgerStatus.RESERVED.value,
            )
        )

    with pytest.raises(IntegrityError), session_scope(pg_session_factory) as session:
        session.add(
            ModelUsageLedger(
                workspace_id=ws1,
                production_run_id=run1,
                provider="gemini",
                model_name="gemini-flash",
                prompt_hash="f" * 64,
                cost_usd=Decimal("-0.010000"),
                status=UsageLedgerStatus.SETTLED.value,
            )
        )
