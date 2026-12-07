"""Security tests verifying approval integrity, HMAC authenticity, and reviewer authorization."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from media_platform.control.approvals import (
    ApprovalService,
    PublishBundle,
    compute_publish_bundle_sha256,
    sign_approval_record,
)
from media_platform.core.errors import SecurityViolationError
from media_platform.db.models.core import ApprovalDecision, ApprovalRecord

SIGNING_KEY = "control-plane-only-hmac-key-minimum-32-bytes-ok"


def _make_bundle_and_record() -> tuple[PublishBundle, ApprovalRecord]:
    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    run_id = uuid.uuid4()
    art_id = uuid.uuid4()
    video_sha = "a" * 64
    signed_at = datetime.now(UTC).replace(microsecond=0)

    bundle = PublishBundle(
        workspace_id=ws_id,
        channel_id=ch_id,
        production_run_id=run_id,
        video_artifact_id=art_id,
        video_sha256=video_sha,
        title="The Locked Door - Ep 1",
        description="A psychological thriller short.",
        tags=("thriller", "shorts"),
        contains_synthetic_media=True,
    )
    bundle_sha = compute_publish_bundle_sha256(bundle)
    sig = sign_approval_record(
        signing_key=SIGNING_KEY,
        workspace_id=ws_id,
        production_run_id=run_id,
        video_artifact_id=art_id,
        approved_video_sha256=video_sha,
        approved_bundle_sha256=bundle_sha,
        decision=ApprovalDecision.APPROVED.value,
        reviewer_id="owner",
        signed_at=signed_at,
    )
    record = ApprovalRecord(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        production_run_id=run_id,
        video_artifact_id=art_id,
        approved_video_sha256=video_sha,
        approved_bundle_sha256=bundle_sha,
        approval_signature=sig,
        decision=ApprovalDecision.APPROVED.value,
        reviewer_id="owner",
        signed_at=signed_at,
    )
    return bundle, record


def test_valid_signed_approval_passes_verification() -> None:
    bundle, record = _make_bundle_and_record()
    svc = ApprovalService(signing_key=SIGNING_KEY, authorized_reviewers={"owner"})
    svc.verify_publish_authorization(
        record=record,
        live_bundle=bundle,
        live_video_sha256=bundle.video_sha256,
    )


def test_post_approval_video_tamper_is_blocked() -> None:
    bundle, record = _make_bundle_and_record()
    svc = ApprovalService(signing_key=SIGNING_KEY, authorized_reviewers={"owner"})
    with pytest.raises(SecurityViolationError, match="live MP4 SHA-256 differs"):
        svc.verify_publish_authorization(
            record=record,
            live_bundle=bundle,
            live_video_sha256="b" * 64,
        )


def test_post_approval_metadata_tamper_is_blocked() -> None:
    bundle, record = _make_bundle_and_record()
    tampered_bundle = bundle.model_copy(update={"title": "Clickbait Edited After Approval"})
    svc = ApprovalService(signing_key=SIGNING_KEY, authorized_reviewers={"owner"})
    with pytest.raises(SecurityViolationError, match="metadata or channel changed"):
        svc.verify_publish_authorization(
            record=record,
            live_bundle=tampered_bundle,
            live_video_sha256=bundle.video_sha256,
        )


def test_forged_db_approval_record_without_control_plane_hmac_is_blocked() -> None:
    bundle, record = _make_bundle_and_record()
    record.approval_signature = "0" * 64
    svc = ApprovalService(signing_key=SIGNING_KEY, authorized_reviewers={"owner"})
    with pytest.raises(SecurityViolationError, match="HMAC signature verification failed"):
        svc.verify_publish_authorization(
            record=record,
            live_bundle=bundle,
            live_video_sha256=bundle.video_sha256,
        )


def test_unauthorized_reviewer_or_invalidated_record_is_blocked() -> None:
    bundle, record = _make_bundle_and_record()
    strict_svc = ApprovalService(signing_key=SIGNING_KEY, authorized_reviewers={"admin_only"})
    with pytest.raises(SecurityViolationError, match="not authorized"):
        strict_svc.verify_publish_authorization(
            record=record,
            live_bundle=bundle,
            live_video_sha256=bundle.video_sha256,
        )

    record.invalidated_at = datetime.now(UTC)
    owner_svc = ApprovalService(signing_key=SIGNING_KEY, authorized_reviewers={"owner"})
    with pytest.raises(SecurityViolationError, match="invalidated"):
        owner_svc.verify_publish_authorization(
            record=record,
            live_bundle=bundle,
            live_video_sha256=bundle.video_sha256,
        )
