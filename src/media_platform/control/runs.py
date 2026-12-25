"""Control Plane explicit ProductionRun state-machine service with DB-backed AuditEvent logging.

Enforces valid lifecycle transitions under `SELECT ... FOR UPDATE`, blocks approval/publish
shortcuts unless an active `APPROVED` `ApprovalRecord` exists in PostgreSQL, and records
immutable `AuditEvent` entries in the same transaction.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.core import (
    ApprovalDecision,
    ApprovalRecord,
    AuditEvent,
    Channel,
    ProductionRun,
    ProductionRunStatus,
)
from media_platform.db.session import session_scope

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

_APPROVAL_GATED_TARGETS = frozenset(
    {
        ProductionRunStatus.APPROVED,
        ProductionRunStatus.PUBLISHED,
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
    """Control Plane service creating and transitioning ProductionRuns atomically with AuditEvents."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def _validate_actor(self, actor: str) -> str:
        cleaned = actor.strip()
        if not cleaned or len(cleaned) > 128:
            msg = "Actor must be 1..128 non-whitespace characters."
            raise ValidationGateError(msg)
        return cleaned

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
            id=uuid.uuid4(),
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
        allow_idempotent: bool = False,
        require_active_approval: bool = True,
    ) -> ProductionRunSnapshot:
        """Atomically validate and execute a ProductionRun state transition with AuditEvent."""
        clean_actor = self._validate_actor(actor)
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
            if allow_idempotent:
                return ProductionRunSnapshot.from_orm_run(run)
            validate_run_transition(current_status, target_status)

        validate_run_transition(current_status, target_status)

        if require_active_approval and target_status in _APPROVAL_GATED_TARGETS:
            active_approval = session.scalar(
                select(ApprovalRecord).where(
                    ApprovalRecord.workspace_id == workspace_id,
                    ApprovalRecord.production_run_id == production_run_id,
                    ApprovalRecord.decision == ApprovalDecision.APPROVED.value,
                    ApprovalRecord.invalidated_at.is_(None),
                )
            )
            if active_approval is None:
                msg = (
                    f"Cannot transition ProductionRun {production_run_id} to "
                    f"'{target_status.value}' without an active APPROVED ApprovalRecord."
                )
                raise SecurityViolationError(
                    msg,
                    context={
                        "workspace_id": str(workspace_id),
                        "production_run_id": str(production_run_id),
                        "target_status": target_status.value,
                    },
                )

        run.status = target_status.value
        if production_package is not None:
            run.production_package = dict(production_package)
        if qa_report is not None:
            run.qa_report = dict(qa_report)
        session.flush()

        session.add(
            AuditEvent(
                workspace_id=workspace_id,
                actor=clean_actor,
                event_type="PRODUCTION_RUN_TRANSITION",
                resource_type="production_run",
                resource_id=str(run.id),
                details_json={
                    "from_status": current_status.value,
                    "to_status": target_status.value,
                    "reason": reason[:1000],
                },
            )
        )
        session.flush()

        with bind_log_context(workspace_id=workspace_id, production_run_id=run.id):
            logger.info(
                "production_run_transitioned",
                from_status=current_status.value,
                to_status=target_status.value,
                actor=clean_actor,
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
        allow_idempotent: bool = False,
        require_active_approval: bool = True,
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
                allow_idempotent=allow_idempotent,
                require_active_approval=require_active_approval,
            )
