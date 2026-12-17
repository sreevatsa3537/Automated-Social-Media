"""Security tests verifying approval integrity, v2 HMAC replay protection, key rotation, and auth."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import ValidationError

from media_platform.control.approvals import (
    ApprovalService,
    PublishBundle,
    compute_publish_bundle_sha256,
    sign_approval_record,
)
from media_platform.core.errors import SecurityViolationError
from media_platform.db.models.core import ApprovalDecision, ApprovalRecord

SIGNING_KEY_V1 = "control-plane-only-hmac-key-minimum-32-bytes-v1"
SIGNING_KEY_V2 = "rotated-control-plane-hmac-key-minimum-32-bytes-v2"


def _make_bundle_and_record(
    *,
    signing_key: str = SIGNING_KEY_V1,
    signing_key_id: str = "primary",
    signature_version: str = "v2",
) -> tuple[PublishBundle, ApprovalRecord]:
    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    run_id = uuid.uuid4()
    art_id = uuid.uuid4()
    approval_id = uuid.uuid4()
    video_sha = "a" * 64
    signed_at = datetime.now(UTC)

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
        signing_key=signing_key,
        workspace_id=ws_id,
        production_run_id=run_id,
        video_artifact_id=art_id,
        approved_video_sha256=video_sha,
        approved_bundle_sha256=bundle_sha,
        decision=ApprovalDecision.APPROVED.value,
        reviewer_id="owner",
        signed_at=signed_at,
        approval_id=approval_id if signature_version == "v2" else None,
        signing_key_id=signing_key_id,
        signature_version=signature_version,
    )
    record = ApprovalRecord(
        id=approval_id,
        workspace_id=ws_id,
        production_run_id=run_id,
        video_artifact_id=art_id,
        approved_video_sha256=video_sha,
        approved_bundle_sha256=bundle_sha,
        approval_signature=sig,
        signing_key_id=signing_key_id,
        signature_version=signature_version,
        decision=ApprovalDecision.APPROVED.value,
        reviewer_id="owner",
        signed_at=signed_at,
    )
    return bundle, record


def test_valid_signed_approval_passes_verification() -> None:
    bundle, record = _make_bundle_and_record()
    svc = ApprovalService(signing_key=SIGNING_KEY_V1, authorized_reviewers={"owner"})
    svc.verify_publish_authorization(
        record=record,
        live_bundle=bundle,
        live_video_sha256=bundle.video_sha256,
    )


def test_v2_signature_binds_approval_id_and_microsecond_timestamp_against_replay() -> None:
    bundle, record = _make_bundle_and_record(signature_version="v2")
    svc = ApprovalService(signing_key=SIGNING_KEY_V1, authorized_reviewers={"owner"})

    # Replaying the exact signature under a different approval_id MUST fail
    replayed_id = ApprovalRecord(
        id=uuid.uuid4(),
        workspace_id=record.workspace_id,
        production_run_id=record.production_run_id,
        video_artifact_id=record.video_artifact_id,
        approved_video_sha256=record.approved_video_sha256,
        approved_bundle_sha256=record.approved_bundle_sha256,
        approval_signature=record.approval_signature,
        signing_key_id=record.signing_key_id,
        signature_version="v2",
        decision=record.decision,
        reviewer_id=record.reviewer_id,
        signed_at=record.signed_at,
    )
    with pytest.raises(SecurityViolationError, match="HMAC signature verification failed"):
        svc.verify_publish_authorization(
            record=replayed_id,
            live_bundle=bundle,
            live_video_sha256=bundle.video_sha256,
        )

    # Shifting signed_at by 1 microsecond MUST fail (no whole-second truncation ambiguity)
    shifted = ApprovalRecord(
        id=record.id,
        workspace_id=record.workspace_id,
        production_run_id=record.production_run_id,
        video_artifact_id=record.video_artifact_id,
        approved_video_sha256=record.approved_video_sha256,
        approved_bundle_sha256=record.approved_bundle_sha256,
        approval_signature=record.approval_signature,
        signing_key_id=record.signing_key_id,
        signature_version="v2",
        decision=record.decision,
        reviewer_id=record.reviewer_id,
        signed_at=record.signed_at + timedelta(microseconds=1),
    )
    with pytest.raises(SecurityViolationError, match="HMAC signature verification failed"):
        svc.verify_publish_authorization(
            record=shifted,
            live_bundle=bundle,
            live_video_sha256=bundle.video_sha256,
        )


def test_signing_key_rotation_and_low_entropy_rejection() -> None:
    # Low-entropy key rejected fail-closed
    with pytest.raises(SecurityViolationError, match="insufficient entropy"):
        ApprovalService(signing_key="a" * 40, authorized_reviewers={"owner"})

    # Historical record signed with k1 verifies under rotated k2 service holding verification_keys
    bundle_k1, record_k1 = _make_bundle_and_record(
        signing_key=SIGNING_KEY_V1, signing_key_id="k1", signature_version="v2"
    )
    rotated_svc = ApprovalService(
        signing_key=SIGNING_KEY_V2,
        signing_key_id="k2",
        verification_keys={"k1": SIGNING_KEY_V1},
        authorized_reviewers={"owner"},
    )
    rotated_svc.verify_publish_authorization(
        record=record_k1,
        live_bundle=bundle_k1,
        live_video_sha256=bundle_k1.video_sha256,
    )

    # Once k1 is retired from verification_keys, k1 records fail closed
    retired_svc = ApprovalService(
        signing_key=SIGNING_KEY_V2,
        signing_key_id="k2",
        authorized_reviewers={"owner"},
    )
    with pytest.raises(SecurityViolationError, match="HMAC signature verification failed"):
        retired_svc.verify_publish_authorization(
            record=record_k1,
            live_bundle=bundle_k1,
            live_video_sha256=bundle_k1.video_sha256,
        )


def test_legacy_v1_rejection_flag_and_non_hex_bundle_hash() -> None:
    bundle_v1, record_v1 = _make_bundle_and_record(signature_version="v1")
    svc = ApprovalService(signing_key=SIGNING_KEY_V1, authorized_reviewers={"owner"})

    svc.verify_publish_authorization(
        record=record_v1,
        live_bundle=bundle_v1,
        live_video_sha256=bundle_v1.video_sha256,
        allow_legacy_v1=True,
    )
    with pytest.raises(SecurityViolationError, match="legacy v1"):
        svc.verify_publish_authorization(
            record=record_v1,
            live_bundle=bundle_v1,
            live_video_sha256=bundle_v1.video_sha256,
            allow_legacy_v1=False,
        )

    with pytest.raises(ValidationError):
        PublishBundle(
            workspace_id=uuid.uuid4(),
            channel_id=uuid.uuid4(),
            production_run_id=uuid.uuid4(),
            video_artifact_id=uuid.uuid4(),
            video_sha256="z" * 64,
            title="Bad Hash",
        )


def test_post_approval_video_tamper_is_blocked() -> None:
    bundle, record = _make_bundle_and_record()
    svc = ApprovalService(signing_key=SIGNING_KEY_V1, authorized_reviewers={"owner"})
    with pytest.raises(SecurityViolationError, match="live MP4 SHA-256 differs"):
        svc.verify_publish_authorization(
            record=record,
            live_bundle=bundle,
            live_video_sha256="b" * 64,
        )


def test_post_approval_metadata_tamper_is_blocked() -> None:
    bundle, record = _make_bundle_and_record()
    tampered_bundle = bundle.model_copy(update={"title": "Clickbait Edited After Approval"})
    svc = ApprovalService(signing_key=SIGNING_KEY_V1, authorized_reviewers={"owner"})
    with pytest.raises(SecurityViolationError, match="metadata or channel changed"):
        svc.verify_publish_authorization(
            record=record,
            live_bundle=tampered_bundle,
            live_video_sha256=bundle.video_sha256,
        )


def test_forged_db_approval_record_without_control_plane_hmac_is_blocked() -> None:
    bundle, record = _make_bundle_and_record()
    record.approval_signature = "0" * 64
    svc = ApprovalService(signing_key=SIGNING_KEY_V1, authorized_reviewers={"owner"})
    with pytest.raises(SecurityViolationError, match="HMAC signature verification failed"):
        svc.verify_publish_authorization(
            record=record,
            live_bundle=bundle,
            live_video_sha256=bundle.video_sha256,
        )


def test_unauthorized_reviewer_or_invalidated_record_is_blocked() -> None:
    bundle, record = _make_bundle_and_record()
    strict_svc = ApprovalService(signing_key=SIGNING_KEY_V1, authorized_reviewers={"admin_only"})
    with pytest.raises(SecurityViolationError, match="not authorized"):
        strict_svc.verify_publish_authorization(
            record=record,
            live_bundle=bundle,
            live_video_sha256=bundle.video_sha256,
        )

    record.invalidated_at = datetime.now(UTC)
    owner_svc = ApprovalService(signing_key=SIGNING_KEY_V1, authorized_reviewers={"owner"})
    with pytest.raises(SecurityViolationError, match="invalidated"):
        owner_svc.verify_publish_authorization(
            record=record,
            live_bundle=bundle,
            live_video_sha256=bundle.video_sha256,
        )


_ = (parse_qs, urlparse)
