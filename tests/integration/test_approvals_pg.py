"""PostgreSQL 16 integration tests for ApprovalService persistence, cross-checks, and concurrency."""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.control.approvals import ApprovalService, PublishBundle
from media_platform.core.errors import SecurityViolationError
from media_platform.db.models.core import (
    ApprovalDecision,
    ApprovalRecord,
    Artifact,
    AuditEvent,
    Channel,
    ProductionRun,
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

KEY_V1 = "control-plane-integration-signing-key-v1-ok"
KEY_V2 = "control-plane-integration-signing-key-v2-ok"


def test_postgres_approval_recording_artifact_checks_rotation_and_concurrency(
    pg_session_factory: sessionmaker[Session],
) -> None:
    ws_id = uuid.uuid4()
    ch1, ch2 = uuid.uuid4(), uuid.uuid4()
    run_id = uuid.uuid4()
    art_id = uuid.uuid4()
    video_sha = "a" * 64

    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"app-ws-{ws_id.hex[:8]}", name="Approval WS"))
        session.flush()
        session.add_all(
            [
                Channel(id=ch1, workspace_id=ws_id, slug="ch1", name="Channel 1"),
                Channel(id=ch2, workspace_id=ws_id, slug="ch2", name="Channel 2"),
            ]
        )
        session.flush()
        session.add(
            ProductionRun(id=run_id, workspace_id=ws_id, channel_id=ch1, engine_type="FICTION")
        )
        session.flush()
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

    svc_v1 = ApprovalService(
        signing_key=KEY_V1,
        signing_key_id="k1",
        authorized_reviewers={"owner", "editor"},
    )
    good_bundle = PublishBundle(
        workspace_id=ws_id,
        channel_id=ch1,
        production_run_id=run_id,
        video_artifact_id=art_id,
        video_sha256=video_sha,
        title="Ep 1: The Locked Hallway",
        tags=("thriller", "shorts"),
    )

    # Mismatched channel_id MUST fail closed before signing
    wrong_channel = good_bundle.model_copy(update={"channel_id": ch2})
    with pytest.raises(SecurityViolationError, match="channel_id"), session_scope(
        pg_session_factory
    ) as session:
        svc_v1.record_decision_in_session(
            session,
            bundle=wrong_channel,
            decision=ApprovalDecision.APPROVED,
            reviewer_id="owner",
        )

    # Mismatched Artifact sha256_hash MUST fail closed before signing
    wrong_hash = good_bundle.model_copy(update={"video_sha256": "b" * 64})
    with pytest.raises(SecurityViolationError, match="stored Artifact sha256_hash"), session_scope(
        pg_session_factory
    ) as session:
        svc_v1.record_decision_in_session(
            session,
            bundle=wrong_hash,
            decision=ApprovalDecision.APPROVED,
            reviewer_id="owner",
        )

    # Concurrent approval submissions serialize via ProductionRun FOR UPDATE -> strictly 1 active row
    def _approve(actor: str) -> uuid.UUID:
        with session_scope(pg_session_factory) as session:
            rec = svc_v1.record_decision_in_session(
                session,
                bundle=good_bundle,
                decision=ApprovalDecision.APPROVED,
                reviewer_id=actor,
            )
            return rec.id

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(_approve, ["owner", "editor", "owner", "editor"]))
    assert len(set(ids)) == 4

    with session_scope(pg_session_factory) as session:
        active = list(
            session.scalars(
                select(ApprovalRecord).where(
                    ApprovalRecord.production_run_id == run_id,
                    ApprovalRecord.invalidated_at.is_(None),
                )
            )
        )
        audits = list(
            session.scalars(
                select(AuditEvent).where(AuditEvent.workspace_id == ws_id)
            )
        )
        assert len(active) == 1
        assert len(audits) == 4
        active_record = active[0]
        assert active_record.signature_version == "v2"
        assert active_record.signing_key_id == "k1"

    # Key rotation: k2 service holding verification_keys={"k1": KEY_V1} verifies persisted k1 row
    svc_v2 = ApprovalService(
        signing_key=KEY_V2,
        signing_key_id="k2",
        verification_keys={"k1": KEY_V1},
        authorized_reviewers={"owner", "editor"},
    )
    svc_v2.verify_publish_authorization(
        record=active_record,
        live_bundle=good_bundle,
        live_video_sha256=video_sha,
    )
