"""Control Plane explicit ProductionRun state-machine service with cryptographic approval gates.

Security & lifecycle guarantees:
1. All transitions lock `ProductionRun FOR UPDATE` scoped to `(workspace_id, id)`.
2. Transitioning to `APPROVED` unconditionally requires a configured `ApprovalService` and an
   explicit `PublishBundle` verified via HMAC-SHA256, signing-key ID/rotation keyring, reviewer
   allowlist, `run.channel_id`, `Artifact.sha256_hash`, and canonical bundle digest.
3. No public bypass flag exists to weaken approval verification.
4. Departing `APPROVED` or entering rework (`SCRIPTING`, `PRODUCING_ASSETS`, `RENDERING`,
   `QA_CHECK`) atomically invalidates all active `ApprovalRecord` rows on the run so stale
   approvals can never authorize subsequent revisions.
5. Generic `transition_run()` cannot mark a run `PUBLISHED`; callers must use
   `record_publication()` with a verified `PublicationReceipt` and cryptographic approval check.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.control.approvals import (
    ApprovalService,
    PublishBundle,
    compute_publish_bundle_sha256,
    invalidate_active_approvals_in_session,
)
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.core import (
    AuditEvent,
    Channel,
    ProductionRun,
    ProductionRunStatus,
)
from media_platform.db.session import session_scope
from media_platform.ports.storage import validate_sha256_hex

logger = get_logger(__name__)

ALLOWED_RUN_TRANSITIONS: dict[ProductionRunStatus, frozenset[ProductionRunStatus]] = {
    ProductionRunStatus.CREATED: frozenset(
        {
            ProductionRunStatus.SCRIPTING,
            ProductionRunStatus.PAUSED_BUDGET_LIMIT,
            ProductionRunStatus.FAILED,
        }
    ),
    ProductionRunStatus.SCRIPTING: frozenset(
        {
            ProductionRunStatus.PRODUCING_ASSETS,
            ProductionRunStatus.PAUSED_BUDGET_LIMIT,
            ProductionRunStatus.FAILED,
        }
    ),
    ProductionRunStatus.PRODUCING_ASSETS: frozenset(
        {
            ProductionRunStatus.RENDERING,
            ProductionRunStatus.PAUSED_BUDGET_LIMIT,
            ProductionRunStatus.FAILED,
        }
    ),
    ProductionRunStatus.RENDERING: frozenset(
        {
            ProductionRunStatus.QA_CHECK,
            ProductionRunStatus.FAILED,
        }
    ),
    ProductionRunStatus.QA_CHECK: frozenset(
        {
            ProductionRunStatus.AWAITING_APPROVAL,
            ProductionRunStatus.RENDERING,
            ProductionRunStatus.FAILED,
        }
    ),
    ProductionRunStatus.AWAITING_APPROVAL: frozenset(
        {
            ProductionRunStatus.APPROVED,
            ProductionRunStatus.SCRIPTING,
            ProductionRunStatus.PRODUCING_ASSETS,
            ProductionRunStatus.RENDERING,
            ProductionRunStatus.FAILED,
        }
    ),
    ProductionRunStatus.APPROVED: frozenset(
        {
            ProductionRunStatus.PUBLISHED,
            ProductionRunStatus.AWAITING_APPROVAL,
            ProductionRunStatus.FAILED,
        }
    ),
    ProductionRunStatus.PAUSED_BUDGET_LIMIT: frozenset(
        {
            ProductionRunStatus.SCRIPTING,
            ProductionRunStatus.PRODUCING_ASSETS,
            ProductionRunStatus.FAILED,
        }
    ),
    ProductionRunStatus.FAILED: frozenset(
        {
            ProductionRunStatus.SCRIPTING,
            ProductionRunStatus.PRODUCING_ASSETS,
            ProductionRunStatus.RENDERING,
        }
    ),
    ProductionRunStatus.PUBLISHED: frozenset(),
}

_REWORK_TARGET_STATES = frozenset(
    {
        ProductionRunStatus.SCRIPTING,
        ProductionRunStatus.PRODUCING_ASSETS,
        ProductionRunStatus.RENDERING,
        ProductionRunStatus.QA_CHECK,
    }
)


def is_run_transition_allowed(
    current: ProductionRunStatus,
    target: ProductionRunStatus,
) -> bool:
    """Return True iff `current -> target` is a permitted ProductionRun state transition."""
    return target in ALLOWED_RUN_TRANSITIONS[current]


def validate_run_transition(
    current: ProductionRunStatus,
    target: ProductionRunStatus,
) -> None:
    """Raise ValidationGateError if `current -> target` violates the ProductionRun state graph."""
    if not is_run_transition_allowed(current, target):
        allowed = sorted(s.value for s in ALLOWED_RUN_TRANSITIONS[current])
        msg = (
            f"Illegal ProductionRun transition: '{current.value}' -> '{target.value}'. "
            f"Allowed targets: {allowed}."
        )
        raise ValidationGateError(
            msg,
            context={
                "from_status": current.value,
                "to_status": target.value,
                "allowed_targets": allowed,
            },
        )


class PublicationReceipt(BaseModel):
    """External platform publication receipt required before marking a run PUBLISHED.

    In Phase 6, official YouTube/Instagram publisher adapters persist a durable
    `publication_records` row and supply its ID + remote platform identifier here.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: Literal["youtube", "instagram"]
    remote_media_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=128)
    published_url: str | None = Field(default=None, max_length=512)
    publication_record_id: uuid.UUID | None = None


class ProductionRunSnapshot(BaseModel):
    """Immutable snapshot of a ProductionRun's lifecycle state."""

    model_config = ConfigDict(frozen=True)

    production_run_id: uuid.UUID
    workspace_id: uuid.UUID
    channel_id: uuid.UUID
    engine_type: str
    status: ProductionRunStatus
    episode_id: uuid.UUID | None
    total_cost_usd: Decimal

    @classmethod
    def from_orm_run(cls, run: ProductionRun) -> ProductionRunSnapshot:
        return cls(
            production_run_id=run.id,
            workspace_id=run.workspace_id,
            channel_id=run.channel_id,
            engine_type=run.engine_type,
            status=ProductionRunStatus(run.status),
            episode_id=run.episode_id,
            total_cost_usd=Decimal(str(run.total_cost_usd)),
        )


class ProductionRunLifecycleService:
    """Control Plane service creating, transitioning, and publishing ProductionRuns safely."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        approval_service: ApprovalService | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._approval_service = approval_service

    def _validate_actor(self, actor: str) -> str:
        cleaned = actor.strip()
        if not cleaned or len(cleaned) > 128:
            msg = "Actor must be 1..128 non-whitespace characters."
            raise ValidationGateError(msg)
        return cleaned

    def _verify_cryptographic_approval_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        publish_bundle: PublishBundle | None,
        live_video_sha256: str | None,
        allow_legacy_v1: bool,
    ) -> uuid.UUID:
        if self._approval_service is None:
            msg = (
                "Approval verification blocked: ProductionRunLifecycleService has no "
                "ApprovalService configured (fail-closed)."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "workspace_id": str(workspace_id),
                    "production_run_id": str(production_run_id),
                },
            )
        if publish_bundle is None:
            msg = (
                "Approval verification blocked: an explicit PublishBundle is required to "
                "cryptographically verify approval integrity and HMAC authenticity."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "workspace_id": str(workspace_id),
                    "production_run_id": str(production_run_id),
                },
            )
        if (
            publish_bundle.workspace_id != workspace_id
            or publish_bundle.production_run_id != production_run_id
        ):
            msg = (
                "Approval verification blocked: PublishBundle workspace_id or "
                "production_run_id does not match the target ProductionRun."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "workspace_id": str(workspace_id),
                    "production_run_id": str(production_run_id),
                },
            )

        verified = self._approval_service.verify_active_approval_in_session(
            session,
            live_bundle=publish_bundle,
            live_video_sha256=live_video_sha256,
            allow_legacy_v1=allow_legacy_v1,
        )
        return verified.id

    def create_run_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
        engine_type: str,
        actor: str = "system",
        episode_id: uuid.UUID | None = None,
        package_schema_version: str = "1.0",
        production_run_id: uuid.UUID | None = None,
    ) -> ProductionRunSnapshot:
        """Create a new ProductionRun in CREATED status inside an existing workspace channel."""
        clean_actor = self._validate_actor(actor)
        clean_engine = engine_type.strip().upper()
        if not clean_engine or len(clean_engine) > 32:
            msg = "engine_type must be 1..32 non-whitespace characters."
            raise ValidationGateError(msg)

        channel = session.scalar(
            select(Channel).where(
                Channel.workspace_id == workspace_id,
                Channel.id == channel_id,
            )
        )
        if channel is None:
            msg = f"Channel {channel_id} not found in workspace {workspace_id}."
            raise LookupError(msg)

        run = ProductionRun(
            id=production_run_id if production_run_id is not None else uuid.uuid4(),
            workspace_id=workspace_id,
            channel_id=channel_id,
            engine_type=clean_engine,
            package_schema_version=package_schema_version,
            episode_id=episode_id,
            status=ProductionRunStatus.CREATED.value,
        )
        session.add(run)
        session.flush()

        session.add(
            AuditEvent(
                workspace_id=workspace_id,
                actor=clean_actor,
                event_type="PRODUCTION_RUN_CREATED",
                resource_type="production_run",
                resource_id=str(run.id),
                details_json={
                    "channel_id": str(channel_id),
                    "engine_type": clean_engine,
                    "episode_id": str(episode_id) if episode_id is not None else None,
                    "status": ProductionRunStatus.CREATED.value,
                },
            )
        )
        session.flush()

        with bind_log_context(workspace_id=workspace_id, production_run_id=run.id):
            logger.info(
                "production_run_created",
                channel_id=str(channel_id),
                engine_type=clean_engine,
                actor=clean_actor,
            )
        return ProductionRunSnapshot.from_orm_run(run)

    def create_run(
        self,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
        engine_type: str,
        actor: str = "system",
        episode_id: uuid.UUID | None = None,
        package_schema_version: str = "1.0",
        production_run_id: uuid.UUID | None = None,
    ) -> ProductionRunSnapshot:
        with session_scope(self._session_factory) as session:
            return self.create_run_in_session(
                session,
                workspace_id=workspace_id,
                channel_id=channel_id,
                engine_type=engine_type,
                actor=actor,
                episode_id=episode_id,
                package_schema_version=package_schema_version,
                production_run_id=production_run_id,
            )

    def transition_run_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        target_status: ProductionRunStatus,
        actor: str,
        reason: str = "",
        production_package: dict[str, Any] | None = None,
        qa_report: dict[str, Any] | None = None,
        publish_bundle: PublishBundle | None = None,
        live_video_sha256: str | None = None,
        allow_idempotent: bool = False,
        allow_legacy_v1: bool = True,
    ) -> ProductionRunSnapshot:
        """Atomically validate and execute a ProductionRun state transition with AuditEvent.

        - Generic transitions to `PUBLISHED` are forbidden; use `record_publication_in_session()`.
        - Transitions to `APPROVED` unconditionally verify cryptographic HMAC approval integrity.
        - Rework or departure from `APPROVED` invalidates all active approvals atomically.
        """
        clean_actor = self._validate_actor(actor)
        if target_status == ProductionRunStatus.PUBLISHED:
            msg = (
                "Generic lifecycle transition to PUBLISHED is forbidden; use "
                "record_publication_in_session() with a verified PublicationReceipt and "
                "cryptographic PublishBundle approval check."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "workspace_id": str(workspace_id),
                    "production_run_id": str(production_run_id),
                },
            )

        run = session.scalar(
            select(ProductionRun)
            .where(
                ProductionRun.workspace_id == workspace_id,
                ProductionRun.id == production_run_id,
            )
            .with_for_update()
        )
        if run is None:
            msg = f"ProductionRun {production_run_id} not found in workspace {workspace_id}."
            raise LookupError(msg)

        current_status = ProductionRunStatus(run.status)
        if current_status == target_status:
            if not allow_idempotent:
                validate_run_transition(current_status, target_status)
            if production_package is not None or qa_report is not None:
                msg = (
                    "Idempotent no-op ProductionRun transition cannot mutate "
                    "production_package or qa_report."
                )
                raise ValidationGateError(
                    msg,
                    context={
                        "production_run_id": str(production_run_id),
                        "status": current_status.value,
                    },
                )
            if target_status == ProductionRunStatus.APPROVED:
                self._verify_cryptographic_approval_in_session(
                    session,
                    workspace_id=workspace_id,
                    production_run_id=production_run_id,
                    publish_bundle=publish_bundle,
                    live_video_sha256=live_video_sha256,
                    allow_legacy_v1=allow_legacy_v1,
                )
            return ProductionRunSnapshot.from_orm_run(run)

        validate_run_transition(current_status, target_status)

        verified_approval_id: uuid.UUID | None = None
        invalidated_approval_ids: list[uuid.UUID] = []

        if target_status == ProductionRunStatus.APPROVED:
            if production_package is not None or qa_report is not None:
                msg = (
                    "Cannot mutate production_package or qa_report while transitioning to APPROVED."
                )
                raise ValidationGateError(msg)
            verified_approval_id = self._verify_cryptographic_approval_in_session(
                session,
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                publish_bundle=publish_bundle,
                live_video_sha256=live_video_sha256,
                allow_legacy_v1=allow_legacy_v1,
            )
        elif (
            current_status == ProductionRunStatus.APPROVED
            or target_status in _REWORK_TARGET_STATES
            or production_package is not None
            or qa_report is not None
        ):
            invalidated_approval_ids = invalidate_active_approvals_in_session(
                session,
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                actor=clean_actor,
                reason=(
                    f"Run transitioned {current_status.value} -> {target_status.value}"
                    + (f": {reason}" if reason else "")
                ),
            )

        run.status = target_status.value
        if production_package is not None:
            run.production_package = dict(production_package)
        if qa_report is not None:
            run.qa_report = dict(qa_report)
        session.flush()

        details: dict[str, Any] = {
            "from_status": current_status.value,
            "to_status": target_status.value,
            "reason": reason[:1000],
        }
        if verified_approval_id is not None:
            details["verified_approval_id"] = str(verified_approval_id)
        if invalidated_approval_ids:
            details["invalidated_approval_ids"] = [str(aid) for aid in invalidated_approval_ids]

        session.add(
            AuditEvent(
                workspace_id=workspace_id,
                actor=clean_actor,
                event_type="PRODUCTION_RUN_TRANSITION",
                resource_type="production_run",
                resource_id=str(run.id),
                details_json=details,
            )
        )
        session.flush()

        with bind_log_context(workspace_id=workspace_id, production_run_id=run.id):
            logger.info(
                "production_run_transitioned",
                from_status=current_status.value,
                to_status=target_status.value,
                actor=clean_actor,
                invalidated_approvals=len(invalidated_approval_ids),
            )
        return ProductionRunSnapshot.from_orm_run(run)

    def transition_run(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        target_status: ProductionRunStatus,
        actor: str,
        reason: str = "",
        production_package: dict[str, Any] | None = None,
        qa_report: dict[str, Any] | None = None,
        publish_bundle: PublishBundle | None = None,
        live_video_sha256: str | None = None,
        allow_idempotent: bool = False,
        allow_legacy_v1: bool = True,
    ) -> ProductionRunSnapshot:
        with session_scope(self._session_factory) as session:
            return self.transition_run_in_session(
                session,
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                target_status=target_status,
                actor=actor,
                reason=reason,
                production_package=production_package,
                qa_report=qa_report,
                publish_bundle=publish_bundle,
                live_video_sha256=live_video_sha256,
                allow_idempotent=allow_idempotent,
                allow_legacy_v1=allow_legacy_v1,
            )

    def record_publication_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        publish_bundle: PublishBundle,
        live_video_sha256: str,
        receipt: PublicationReceipt,
        actor: str,
        allow_legacy_v1: bool = True,
    ) -> ProductionRunSnapshot:
        """Transition APPROVED -> PUBLISHED only with verified HMAC approval + platform receipt.

        Idempotent when re-invoked with the exact same receipt and approved bundle/video hashes;
        fails closed on conflicting duplicate publication attempts.
        """
        clean_actor = self._validate_actor(actor)
        normalized_video_sha = validate_sha256_hex(live_video_sha256)
        bundle_sha = compute_publish_bundle_sha256(publish_bundle)

        run = session.scalar(
            select(ProductionRun)
            .where(
                ProductionRun.workspace_id == workspace_id,
                ProductionRun.id == production_run_id,
            )
            .with_for_update()
        )
        if run is None:
            msg = f"ProductionRun {production_run_id} not found in workspace {workspace_id}."
            raise LookupError(msg)

        current_status = ProductionRunStatus(run.status)
        if current_status == ProductionRunStatus.PUBLISHED:
            existing_pub = session.scalar(
                select(AuditEvent)
                .where(
                    AuditEvent.workspace_id == workspace_id,
                    AuditEvent.event_type == "PRODUCTION_RUN_PUBLISHED",
                    AuditEvent.resource_type == "production_run",
                    AuditEvent.resource_id == str(run.id),
                )
                .order_by(AuditEvent.created_at.desc())
            )
            if existing_pub is not None:
                d = existing_pub.details_json
                if (
                    d.get("platform") == receipt.platform
                    and d.get("remote_media_id") == receipt.remote_media_id
                    and d.get("idempotency_key") == receipt.idempotency_key
                    and d.get("video_artifact_id") == str(publish_bundle.video_artifact_id)
                    and d.get("approved_video_sha256") == normalized_video_sha
                    and d.get("approved_bundle_sha256") == bundle_sha
                ):
                    return ProductionRunSnapshot.from_orm_run(run)
            msg = (
                f"Duplicate publication conflict: ProductionRun {production_run_id} is already "
                "PUBLISHED with a different receipt or artifact revision."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "workspace_id": str(workspace_id),
                    "production_run_id": str(production_run_id),
                    "platform": receipt.platform,
                    "remote_media_id": receipt.remote_media_id,
                },
            )

        validate_run_transition(current_status, ProductionRunStatus.PUBLISHED)

        verified_approval_id = self._verify_cryptographic_approval_in_session(
            session,
            workspace_id=workspace_id,
            production_run_id=production_run_id,
            publish_bundle=publish_bundle,
            live_video_sha256=normalized_video_sha,
            allow_legacy_v1=allow_legacy_v1,
        )

        run.status = ProductionRunStatus.PUBLISHED.value
        session.flush()

        session.add(
            AuditEvent(
                workspace_id=workspace_id,
                actor=clean_actor,
                event_type="PRODUCTION_RUN_PUBLISHED",
                resource_type="production_run",
                resource_id=str(run.id),
                details_json={
                    "from_status": current_status.value,
                    "to_status": ProductionRunStatus.PUBLISHED.value,
                    "verified_approval_id": str(verified_approval_id),
                    "platform": receipt.platform,
                    "remote_media_id": receipt.remote_media_id,
                    "idempotency_key": receipt.idempotency_key,
                    "published_url": receipt.published_url,
                    "publication_record_id": (
                        str(receipt.publication_record_id)
                        if receipt.publication_record_id is not None
                        else None
                    ),
                    "video_artifact_id": str(publish_bundle.video_artifact_id),
                    "approved_video_sha256": normalized_video_sha,
                    "approved_bundle_sha256": bundle_sha,
                },
            )
        )
        session.flush()

        with bind_log_context(workspace_id=workspace_id, production_run_id=run.id):
            logger.info(
                "production_run_published",
                platform=receipt.platform,
                remote_media_id=receipt.remote_media_id,
                verified_approval_id=str(verified_approval_id),
                actor=clean_actor,
            )
        return ProductionRunSnapshot.from_orm_run(run)

    def record_publication(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        publish_bundle: PublishBundle,
        live_video_sha256: str,
        receipt: PublicationReceipt,
        actor: str,
        allow_legacy_v1: bool = True,
    ) -> ProductionRunSnapshot:
        with session_scope(self._session_factory) as session:
            return self.record_publication_in_session(
                session,
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                publish_bundle=publish_bundle,
                live_video_sha256=live_video_sha256,
                receipt=receipt,
                actor=actor,
                allow_legacy_v1=allow_legacy_v1,
            )
