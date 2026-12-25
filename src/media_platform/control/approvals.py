"""Control Plane human approval signing and publish-bundle authorization verification.

Separates three distinct security properties:
1. Integrity: SHA-256 over both the rendered MP4 bytes AND the canonical PublishBundle
   (title, description, tags, channel, disclosure) so post-approval edits invalidate publishing.
2. Authenticity & Key Rotation: Control-Plane-only versioned HMAC-SHA256 signature (`v2`) binding
   unique `approval_id`, `signing_key_id`, microsecond `signed_at`, workspace, run, artifact, and
   hashes so compromised workers cannot forge or replay rows and keys can rotate cleanly.
3. Authorization: Mandatory non-empty reviewer allowlist + workspace/channel/run/artifact scoping.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import unicodedata
import uuid
from collections.abc import Collection, Mapping
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from media_platform.core.config import MIN_SIGNING_KEY_LENGTH
from media_platform.core.errors import SecurityViolationError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.core import (
    ApprovalDecision,
    ApprovalRecord,
    Artifact,
    AuditEvent,
    ProductionRun,
)
from media_platform.ports.storage import validate_sha256_hex

logger = get_logger(__name__)

MIN_SIGNING_KEY_UNIQUE_CHARS = 8
CURRENT_SIGNATURE_VERSION = "v2"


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

    @field_validator("video_sha256")
    @classmethod
    def _validate_video_sha(cls, value: str) -> str:
        return validate_sha256_hex(value)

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
    if len(set(cleaned)) < MIN_SIGNING_KEY_UNIQUE_CHARS:
        msg = (
            "Control Plane approval_signing_key has insufficient entropy "
            f"(require >= {MIN_SIGNING_KEY_UNIQUE_CHARS} distinct characters)."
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
    approval_id: uuid.UUID | None = None,
    signing_key_id: str = "primary",
    signature_version: str = CURRENT_SIGNATURE_VERSION,
) -> bytes:
    if signed_at.tzinfo is None:
        msg = "signed_at must be timezone-aware."
        raise ValueError(msg)

    if signature_version == "v1":
        signed_utc = signed_at.astimezone(UTC).replace(microsecond=0).isoformat()
        payload: dict[str, str] = {
            "workspace_id": str(workspace_id),
            "production_run_id": str(production_run_id),
            "video_artifact_id": str(video_artifact_id),
            "approved_video_sha256": approved_video_sha256.lower(),
            "approved_bundle_sha256": approved_bundle_sha256.lower(),
            "decision": decision,
            "reviewer_id": reviewer_id,
            "signed_at": signed_utc,
        }
    elif signature_version == "v2":
        if approval_id is None:
            msg = "v2 approval signatures require a non-null approval_id."
            raise SecurityViolationError(msg)
        signed_utc = signed_at.astimezone(UTC).isoformat()
        payload = {
            "signature_version": "v2",
            "signing_key_id": signing_key_id,
            "approval_id": str(approval_id),
            "workspace_id": str(workspace_id),
            "production_run_id": str(production_run_id),
            "video_artifact_id": str(video_artifact_id),
            "approved_video_sha256": approved_video_sha256.lower(),
            "approved_bundle_sha256": approved_bundle_sha256.lower(),
            "decision": decision,
            "reviewer_id": reviewer_id,
            "signed_at": signed_utc,
        }
    else:
        msg = f"Unsupported approval signature_version: '{signature_version}'."
        raise SecurityViolationError(msg)

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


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
    approval_id: uuid.UUID | None = None,
    signing_key_id: str = "primary",
    signature_version: str | None = None,
) -> str:
    """Generate a Control-Plane HMAC-SHA256 signature proving record authenticity."""
    key = _validate_signing_key(signing_key)
    resolved_version = signature_version or ("v2" if approval_id is not None else "v1")
    message = _canonical_signature_input(
        workspace_id=workspace_id,
        production_run_id=production_run_id,
        video_artifact_id=video_artifact_id,
        approved_video_sha256=approved_video_sha256,
        approved_bundle_sha256=approved_bundle_sha256,
        decision=decision,
        reviewer_id=reviewer_id,
        signed_at=signed_at,
        approval_id=approval_id,
        signing_key_id=signing_key_id,
        signature_version=resolved_version,
    )
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_approval_signature(
    *,
    signing_key: str,
    record: ApprovalRecord,
    verification_keys: Mapping[str, str] | None = None,
) -> bool:
    """Verify an ApprovalRecord's HMAC signature in constant time (supports key rotation)."""
    version = record.signature_version or "v1"
    kid = record.signing_key_id or "primary"

    if verification_keys is not None:
        resolved_key = verification_keys.get(kid)
        if resolved_key is None:
            return False
    else:
        resolved_key = signing_key

    try:
        expected = sign_approval_record(
            signing_key=resolved_key,
            workspace_id=record.workspace_id,
            production_run_id=record.production_run_id,
            video_artifact_id=record.video_artifact_id,
            approved_video_sha256=record.approved_video_sha256,
            approved_bundle_sha256=record.approved_bundle_sha256,
            decision=record.decision,
            reviewer_id=record.reviewer_id,
            signed_at=record.signed_at,
            approval_id=record.id if version == "v2" else None,
            signing_key_id=kid,
            signature_version=version,
        )
    except (SecurityViolationError, ValueError):
        return False
    return hmac.compare_digest(expected, record.approval_signature)


def invalidate_active_approvals_in_session(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    production_run_id: uuid.UUID,
    actor: str,
    reason: str,
) -> list[uuid.UUID]:
    """Invalidate all active ApprovalRecords for a run inside the caller's transaction.

    Caller should hold `ProductionRun FOR UPDATE` to serialize against concurrent approvals.
    """
    active_records = list(
        session.scalars(
            select(ApprovalRecord)
            .where(
                ApprovalRecord.workspace_id == workspace_id,
                ApprovalRecord.production_run_id == production_run_id,
                ApprovalRecord.invalidated_at.is_(None),
            )
            .with_for_update()
        )
    )
    if not active_records:
        return []

    db_now = session.scalar(select(func.clock_timestamp()))
    invalidated_at = db_now.astimezone(UTC) if isinstance(db_now, datetime) else datetime.now(UTC)

    invalidated_ids: list[uuid.UUID] = []
    for record in active_records:
        record.invalidated_at = invalidated_at
        invalidated_ids.append(record.id)

    session.add(
        AuditEvent(
            workspace_id=workspace_id,
            actor=actor.strip()[:128] or "system",
            event_type="APPROVAL_INVALIDATED",
            resource_type="production_run",
            resource_id=str(production_run_id),
            details_json={
                "invalidated_approval_ids": [str(aid) for aid in invalidated_ids],
                "reason": reason[:1000],
            },
        )
    )
    session.flush()

    with bind_log_context(workspace_id=workspace_id, production_run_id=production_run_id):
        logger.info(
            "approvals_invalidated",
            invalidated_count=len(invalidated_ids),
            actor=actor,
            reason=reason[:300],
        )
    return invalidated_ids


class ApprovalService:
    """Control Plane service creating and verifying cryptographically signed human approvals."""

    def __init__(
        self,
        *,
        signing_key: str,
        authorized_reviewers: Collection[str],
        signing_key_id: str = "primary",
        verification_keys: Mapping[str, str] | None = None,
    ) -> None:
        cleaned_kid = signing_key_id.strip()
        if not cleaned_kid or len(cleaned_kid) > 64:
            msg = "signing_key_id must be 1..64 non-whitespace characters."
            raise SecurityViolationError(msg)

        active_key = _validate_signing_key(signing_key)
        cleaned_reviewers = frozenset(r.strip() for r in authorized_reviewers if r.strip())
        if not cleaned_reviewers:
            msg = "ApprovalService requires at least one authorized reviewer (fail-closed)."
            raise SecurityViolationError(msg)

        keyring: dict[str, str] = {cleaned_kid: active_key}
        if verification_keys is not None:
            for kid, raw_key in verification_keys.items():
                k = kid.strip()
                if not k or len(k) > 64:
                    msg = f"Invalid verification key id: '{kid}'."
                    raise SecurityViolationError(msg)
                validated = _validate_signing_key(raw_key)
                if k in keyring and not hmac.compare_digest(keyring[k], validated):
                    msg = f"Conflicting signing key registered for key_id '{k}'."
                    raise SecurityViolationError(msg)
                keyring[k] = validated

        self._signing_key = active_key
        self._signing_key_id = cleaned_kid
        self._verification_keys = keyring
        self._authorized_reviewers = cleaned_reviewers

    def _assert_reviewer_authorized(self, reviewer_id: str) -> str:
        cleaned = reviewer_id.strip()
        if not cleaned or cleaned not in self._authorized_reviewers:
            msg = f"Reviewer '{cleaned}' is not authorized to approve publications."
            raise SecurityViolationError(msg, context={"reviewer_id": cleaned})
        return cleaned

    def invalidate_active_approvals_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        actor: str,
        reason: str,
    ) -> list[uuid.UUID]:
        """Invalidate all active approvals on a run (locks ProductionRun FOR UPDATE)."""
        run = session.scalar(
            select(ProductionRun)
            .where(
                ProductionRun.workspace_id == workspace_id,
                ProductionRun.id == production_run_id,
            )
            .with_for_update()
        )
        if run is None:
            msg = f"ProductionRun not found in workspace: {production_run_id}"
            raise LookupError(msg)
        return invalidate_active_approvals_in_session(
            session,
            workspace_id=workspace_id,
            production_run_id=production_run_id,
            actor=actor,
            reason=reason,
        )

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

        if run.channel_id != bundle.channel_id:
            msg = (
                f"Approval blocked: bundle channel_id ({bundle.channel_id}) does not match "
                f"ProductionRun channel_id ({run.channel_id})."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "production_run_id": str(bundle.production_run_id),
                    "expected_channel_id": str(run.channel_id),
                    "bundle_channel_id": str(bundle.channel_id),
                },
            )

        artifact = session.scalar(
            select(Artifact).where(
                Artifact.workspace_id == bundle.workspace_id,
                Artifact.production_run_id == bundle.production_run_id,
                Artifact.id == bundle.video_artifact_id,
            )
        )
        if artifact is None:
            msg = (
                f"Artifact {bundle.video_artifact_id} not found for production run "
                f"{bundle.production_run_id}."
            )
            raise LookupError(msg)

        if not hmac.compare_digest(artifact.sha256_hash.lower(), bundle.video_sha256.lower()):
            msg = (
                "Approval blocked: bundle video_sha256 does not match stored Artifact sha256_hash."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "video_artifact_id": str(bundle.video_artifact_id),
                    "artifact_sha256": artifact.sha256_hash.lower(),
                    "bundle_sha256": bundle.video_sha256.lower(),
                },
            )

        db_now = session.scalar(select(func.clock_timestamp()))
        signed_at = (
            db_now.astimezone(UTC) if isinstance(db_now, datetime) else datetime.now(UTC)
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

        approval_id = uuid.uuid4()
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
            approval_id=approval_id,
            signing_key_id=self._signing_key_id,
            signature_version=CURRENT_SIGNATURE_VERSION,
        )

        record = ApprovalRecord(
            id=approval_id,
            workspace_id=bundle.workspace_id,
            production_run_id=bundle.production_run_id,
            video_artifact_id=bundle.video_artifact_id,
            approved_video_sha256=bundle.video_sha256.lower(),
            approved_bundle_sha256=bundle_sha,
            approval_signature=signature,
            signing_key_id=self._signing_key_id,
            signature_version=CURRENT_SIGNATURE_VERSION,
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
                    "approval_id": str(approval_id),
                    "signing_key_id": self._signing_key_id,
                    "signature_version": CURRENT_SIGNATURE_VERSION,
                    "video_artifact_id": str(bundle.video_artifact_id),
                    "approved_bundle_sha256": bundle_sha,
                },
            )
        )
        session.flush()

        with bind_log_context(
            workspace_id=bundle.workspace_id,
            production_run_id=bundle.production_run_id,
        ):
            logger.info(
                "approval_recorded",
                approval_id=str(approval_id),
                decision=decision.value,
                reviewer_id=actor,
                signing_key_id=self._signing_key_id,
                signature_version=CURRENT_SIGNATURE_VERSION,
            )
        return record

    def verify_publish_authorization(
        self,
        *,
        record: ApprovalRecord | None,
        live_bundle: PublishBundle,
        live_video_sha256: str,
        allow_legacy_v1: bool = True,
    ) -> None:
        """Fail closed unless integrity, HMAC authenticity, and reviewer authorization all pass."""
        if record is None:
            msg = "Publish blocked: no active human approval record exists for this production run."
            raise SecurityViolationError(msg)

        normalized_live_sha = validate_sha256_hex(live_video_sha256)

        if not hmac.compare_digest(live_bundle.video_sha256.lower(), normalized_live_sha):
            msg = "Publish blocked: live MP4 SHA-256 differs from PublishBundle video_sha256."
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        if record.invalidated_at is not None or record.decision != ApprovalDecision.APPROVED.value:
            msg = "Publish blocked: approval record is invalidated or not APPROVED."
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        version = record.signature_version or "v1"
        if version == "v1" and not allow_legacy_v1:
            msg = "Publish blocked: legacy v1 approval signature is not permitted."
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        if (
            record.workspace_id != live_bundle.workspace_id
            or record.production_run_id != live_bundle.production_run_id
            or record.video_artifact_id != live_bundle.video_artifact_id
        ):
            msg = (
                "Publish blocked: approval record does not match target workspace, run, or artifact."
            )
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        self._assert_reviewer_authorized(record.reviewer_id)

        if not verify_approval_signature(
            signing_key=self._signing_key,
            record=record,
            verification_keys=self._verification_keys,
        ):
            msg = (
                "Publish blocked: approval record HMAC signature verification failed "
                "(possible forgery or retired signing key)."
            )
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        if not hmac.compare_digest(record.approved_video_sha256.lower(), normalized_live_sha):
            msg = "Publish blocked: live MP4 SHA-256 differs from approved video hash."
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        live_bundle_sha = compute_publish_bundle_sha256(live_bundle)
        if not hmac.compare_digest(record.approved_bundle_sha256.lower(), live_bundle_sha):
            msg = "Publish blocked: publish metadata or channel changed after human approval."
            raise SecurityViolationError(msg, context={"approval_id": str(record.id)})

        with bind_log_context(
            workspace_id=live_bundle.workspace_id,
            production_run_id=live_bundle.production_run_id,
        ):
            logger.info(
                "approval_verified",
                approval_id=str(record.id),
                reviewer_id=record.reviewer_id,
                signature_version=version,
            )

    def verify_active_approval_in_session(
        self,
        session: Session,
        *,
        live_bundle: PublishBundle,
        live_video_sha256: str | None = None,
        allow_legacy_v1: bool = True,
    ) -> ApprovalRecord:
        """Load active approval + DB Artifact/Run and cryptographically verify authorization."""
        run = session.scalar(
            select(ProductionRun).where(
                ProductionRun.workspace_id == live_bundle.workspace_id,
                ProductionRun.id == live_bundle.production_run_id,
            )
        )
        if run is None:
            msg = f"ProductionRun not found in workspace: {live_bundle.production_run_id}"
            raise LookupError(msg)

        if run.channel_id != live_bundle.channel_id:
            msg = (
                f"Approval verification blocked: bundle channel_id ({live_bundle.channel_id}) "
                f"does not match ProductionRun channel_id ({run.channel_id})."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "production_run_id": str(live_bundle.production_run_id),
                    "expected_channel_id": str(run.channel_id),
                    "bundle_channel_id": str(live_bundle.channel_id),
                },
            )

        active_record = session.scalar(
            select(ApprovalRecord).where(
                ApprovalRecord.workspace_id == live_bundle.workspace_id,
                ApprovalRecord.production_run_id == live_bundle.production_run_id,
                ApprovalRecord.decision == ApprovalDecision.APPROVED.value,
                ApprovalRecord.invalidated_at.is_(None),
            )
        )
        if active_record is None:
            msg = (
                f"No active APPROVED ApprovalRecord found for ProductionRun "
                f"{live_bundle.production_run_id}."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "workspace_id": str(live_bundle.workspace_id),
                    "production_run_id": str(live_bundle.production_run_id),
                },
            )

        if (
            active_record.workspace_id != live_bundle.workspace_id
            or active_record.production_run_id != live_bundle.production_run_id
            or active_record.video_artifact_id != live_bundle.video_artifact_id
        ):
            msg = (
                "Publish blocked: approval record does not match target workspace, run, or artifact."
            )
            raise SecurityViolationError(msg, context={"approval_id": str(active_record.id)})

        artifact = session.scalar(
            select(Artifact).where(
                Artifact.workspace_id == live_bundle.workspace_id,
                Artifact.production_run_id == live_bundle.production_run_id,
                Artifact.id == active_record.video_artifact_id,
            )
        )
        if artifact is None:
            msg = (
                f"Approved Artifact {active_record.video_artifact_id} not found for "
                f"ProductionRun {live_bundle.production_run_id}."
            )
            raise SecurityViolationError(
                msg,
                context={"approval_id": str(active_record.id)},
            )

        stored_sha = validate_sha256_hex(artifact.sha256_hash)
        if live_video_sha256 is not None:
            presented_sha = validate_sha256_hex(live_video_sha256)
            if not hmac.compare_digest(presented_sha, stored_sha):
                msg = (
                    "Approval verification blocked: live video SHA-256 differs from "
                    "stored Artifact sha256_hash."
                )
                raise SecurityViolationError(
                    msg,
                    context={"approval_id": str(active_record.id)},
                )
            effective_sha = presented_sha
        else:
            effective_sha = stored_sha

        self.verify_publish_authorization(
            record=active_record,
            live_bundle=live_bundle,
            live_video_sha256=effective_sha,
            allow_legacy_v1=allow_legacy_v1,
        )
        return active_record
