"""Control Plane human approval signing and publish-bundle authorization verification.

Separates three distinct security properties:
1. Integrity: SHA-256 over both the rendered MP4 bytes AND the canonical PublishBundle
   (title, description, tags, channel, disclosure) so post-approval edits invalidate publishing.
2. Authenticity: Control-Plane-only HMAC-SHA256 signature (`approval_signature`) over the record
   so a compromised worker with DB access cannot forge an approval row.
3. Authorization: Mandatory non-empty reviewer allowlist + workspace/run scoping.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import unicodedata
import uuid
from collections.abc import Collection
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from media_platform.core.config import MIN_SIGNING_KEY_LENGTH
from media_platform.core.errors import SecurityViolationError
from media_platform.db.models.core import (
    ApprovalDecision,
    ApprovalRecord,
    AuditEvent,
    ProductionRun,
)


class PublishBundle(BaseModel):
    """Canonical payload locked into a human approval before any public upload (Unicode NFC)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: uuid.UUID
    channel_id: uuid.UUID
    production_run_id: uuid.UUID
    video_artifact_id: uuid.UUID
    video_sha256: str = Field(min_length=64, max_length=64)
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=5000)
    tags: tuple[str, ...] = Field(default_factory=tuple, max_length=25)
    contains_synthetic_media: bool = True

    @field_validator("title", "description", mode="before")
    @classmethod
    def _normalize_text(cls, value: str) -> str:
        return unicodedata.normalize("NFC", value) if isinstance(value, str) else value

    @field_validator("tags", mode="before")
    @classmethod
    def _normalize_tags(cls, value: tuple[str, ...] | list[str]) -> tuple[str, ...]:
        return tuple(unicodedata.normalize("NFC", str(tag)) for tag in value)


def compute_publish_bundle_sha256(bundle: PublishBundle) -> str:
    """Compute canonical SHA-256 digest covering video bytes hash + publishing metadata."""
    canonical = json.dumps(
        bundle.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _validate_signing_key(signing_key: str) -> str:
    cleaned = signing_key.strip()
    if len(cleaned) < MIN_SIGNING_KEY_LENGTH or signing_key != cleaned:
        msg = (
            f"Control Plane approval_signing_key must be at least {MIN_SIGNING_KEY_LENGTH} "
            "characters with no leading/trailing whitespace."
        )
        raise SecurityViolationError(msg)
    return cleaned


def _canonical_signature_input(
    *,
    workspace_id: uuid.UUID,
    production_run_id: uuid.UUID,
    video_artifact_id: uuid.UUID,
    approved_video_sha256: str,
    approved_bundle_sha256: str,
    decision: str,
    reviewer_id: str,
    signed_at: datetime,
) -> bytes:
    if signed_at.tzinfo is None:
        msg = "signed_at must be timezone-aware."
        raise ValueError(msg)
    signed_utc = signed_at.astimezone(UTC).replace(microsecond=0).isoformat()
    payload = {
        "workspace_id": str(workspace_id),
        "production_run_id": str(production_run_id),
        "video_artifact_id": str(video_artifact_id),
        "approved_video_sha256": approved_video_sha256.lower(),
        "approved_bundle_sha256": approved_bundle_sha256.lower(),
        "decision": decision,
        "reviewer_id": reviewer_id,
        "signed_at": signed_utc,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def sign_approval_record(
    *,
    signing_key: str,
    workspace_id: uuid.UUID,
    production_run_id: uuid.UUID,
    video_artifact_id: uuid.UUID,
    approved_video_sha256: str,
    approved_bundle_sha256: str,
    decision: str,
    reviewer_id: str,
    signed_at: datetime,
) -> str:
    """Generate a Control-Plane HMAC-SHA256 signature proving record authenticity."""
    key = _validate_signing_key(signing_key)
    message = _canonical_signature_input(
        workspace_id=workspace_id,
        production_run_id=production_run_id,
        video_artifact_id=video_artifact_id,
        approved_video_sha256=approved_video_sha256,
        approved_bundle_sha256=approved_bundle_sha256,
        decision=decision,
        reviewer_id=reviewer_id,
        signed_at=signed_at,
    )
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_approval_signature(
    *,
    signing_key: str,
    record: ApprovalRecord,
) -> bool:
    """Verify an ApprovalRecord's HMAC signature in constant time."""
    expected = sign_approval_record(
        signing_key=signing_key,
        workspace_id=record.workspace_id,
        production_run_id=record.production_run_id,
        video_artifact_id=record.video_artifact_id,
        approved_video_sha256=record.approved_video_sha256,
        approved_bundle_sha256=record.approved_bundle_sha256,
        decision=record.decision,
        reviewer_id=record.reviewer_id,
        signed_at=record.signed_at,
    )
    return hmac.compare_digest(expected, record.approval_signature)


class ApprovalService:
    """Control Plane service creating and verifying cryptographically signed human approvals."""

    def __init__(
        self,
        *,
        signing_key: str,
        authorized_reviewers: Collection[str],
    ) -> None:
        self._signing_key = _validate_signing_key(signing_key)
        cleaned_reviewers = frozenset(r.strip() for r in authorized_reviewers if r.strip())
        if not cleaned_reviewers:
            msg = "ApprovalService requires at least one authorized reviewer (fail-closed)."
            raise SecurityViolationError(msg)
        self._authorized_reviewers = cleaned_reviewers

    def _assert_reviewer_authorized(self, reviewer_id: str) -> str:
        cleaned = reviewer_id.strip()
        if not cleaned or cleaned not in self._authorized_reviewers:
            msg = f"Reviewer '{cleaned}' is not authorized to approve publications."
            raise SecurityViolationError(msg, context={"reviewer_id": cleaned})
        return cleaned

    def record_decision_in_session(
        self,
        session: Session,
        *,
        bundle: PublishBundle,
        decision: ApprovalDecision,
        reviewer_id: str,
        review_duration_sec: int = 0,
        notes: str | None = None,
    ) -> ApprovalRecord:
        """Sign and persist a human review decision while locking ProductionRun FOR UPDATE."""
        actor = self._assert_reviewer_authorized(reviewer_id)

        # Serialize concurrent approval/rejection submissions on the same ProductionRun.
        run = session.scalar(
            select(ProductionRun)
            .where(
                ProductionRun.workspace_id == bundle.workspace_id,
                ProductionRun.id == bundle.production_run_id,
            )
            .with_for_update()
        )
        if run is None:
            msg = f"ProductionRun not found in workspace: {bundle.production_run_id}"
            raise LookupError(msg)

        db_now = session.scalar(select(func.clock_timestamp()))
        signed_at = (
            db_now.astimezone(UTC).replace(microsecond=0)
            if isinstance(db_now, datetime)
            else datetime.now(UTC).replace(microsecond=0)
        )

        prior_active = session.scalars(
            select(ApprovalRecord).where(
                ApprovalRecord.workspace_id == bundle.workspace_id,
                ApprovalRecord.production_run_id == bundle.production_run_id,
                ApprovalRecord.invalidated_at.is_(None),
            )
        )
        for prior in prior_active:
            prior.invalidated_at = signed_at
        session.flush()

        bundle_sha = compute_publish_bundle_sha256(bundle)
        signature = sign_approval_record(
            signing_key=self._signing_key,
            workspace_id=bundle.workspace_id,
            production_run_id=bundle.production_run_id,
            video_artifact_id=bundle.video_artifact_id,
            approved_video_sha256=bundle.video_sha256.lower(),
            approved_bundle_sha256=bundle_sha,
            decision=decision.value,
            reviewer_id=actor,
            signed_at=signed_at,
        )

        record = ApprovalRecord(
            workspace_id=bundle.workspace_id,
            production_run_id=bundle.production_run_id,
            video_artifact_id=bundle.video_artifact_id,
            approved_video_sha256=bundle.video_sha256.lower(),
            approved_bundle_sha256=bundle_sha,
            approval_signature=signature,
            decision=decision.value,
            reviewer_id=actor,
            review_duration_sec=review_duration_sec,
            notes=notes,
            signed_at=signed_at,
        )
        session.add(record)
        session.add(
            AuditEvent(
                workspace_id=bundle.workspace_id,
                actor=actor,
                event_type=f"APPROVAL_{decision.value}",
                resource_type="production_run",
                resource_id=str(bundle.production_run_id),
                details_json={
                    "video_artifact_id": str(bundle.video_artifact_id),
                    "approved_bundle_sha256": bundle_sha,
                },
            )
        )
        session.flush()
        return record

    def verify_publish_authorization(
        self,
        *,
        record: ApprovalRecord | None,
        live_bundle: PublishBundle,
        live_video_sha256: str,
    ) -> None:
        """Fail closed unless integrity, HMAC authenticity, and reviewer authorization all pass."""
        if record is None:
            msg = "Publish blocked: no active human approval record exists for this production run."
            raise SecurityViolationError(msg)

        if record.invalidated_at is not None or record.decision != ApprovalDecision.APPROVED.value:
            msg = "Publish blocked: approval record is invalidated or not APPROVED."
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        if (
            record.workspace_id != live_bundle.workspace_id
            or record.production_run_id != live_bundle.production_run_id
            or record.video_artifact_id != live_bundle.video_artifact_id
        ):
            msg = "Publish blocked: approval record does not match target workspace, run, or artifact."
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        self._assert_reviewer_authorized(record.reviewer_id)

        if not verify_approval_signature(signing_key=self._signing_key, record=record):
            msg = "Publish blocked: approval record HMAC signature verification failed (possible forgery)."
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        if not hmac.compare_digest(record.approved_video_sha256.lower(), live_video_sha256.lower()):
            msg = "Publish blocked: live MP4 SHA-256 differs from approved video hash."
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        live_bundle_sha = compute_publish_bundle_sha256(live_bundle)
        if not hmac.compare_digest(record.approved_bundle_sha256.lower(), live_bundle_sha):
            msg = "Publish blocked: publish metadata or channel changed after human approval."
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})
