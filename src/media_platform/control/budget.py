"""Control Plane two-phase budget enforcement preventing silent or concurrent overspending.

Guarantees enforced before any network socket opens:
1. Paid inference is BLOCKED unless `allow_paid_inference=True`.
2. Paid models with unknown pricing fail closed (`BudgetEnforcementError`).
3. Concurrent workers for the same workspace are serialized via `SELECT ... FROM workspaces FOR UPDATE`.
4. Effective caps are strictly `min(env_cap, workspace_cap)`.
5. Settlement obeys a strict idempotent state machine scoped to (reservation_id, workspace_id, run_id);
   terminal rows can never be downgraded or double-billed to `production_runs.total_cost_usd`.
6. Ambiguous provider timeouts and stale orphaned reservations lock worst-case cost conservatively
   (`TIMEOUT_UNRECONCILED`) against caps and run totals.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.core.config import PlatformSettings
from media_platform.core.errors import BudgetEnforcementError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.core import (
    ModelUsageLedger,
    ProductionRun,
    UsageLedgerStatus,
    Workspace,
)
from media_platform.db.session import session_scope
from media_platform.ports.llm import BudgetReservation, LLMUsage, ModelProfile

logger = get_logger(__name__)

_ZERO_USD = Decimal("0.000000")


def _effective_ledger_cost_expr() -> object:
    """SQL expression counting SETTLED actual cost + RESERVED/TIMEOUT worst-case holds."""
    return case(
        (ModelUsageLedger.status == UsageLedgerStatus.SETTLED.value, ModelUsageLedger.cost_usd),
        (
            ModelUsageLedger.status.in_(
                [
                    UsageLedgerStatus.RESERVED.value,
                    UsageLedgerStatus.TIMEOUT_UNRECONCILED.value,
                ]
            ),
            ModelUsageLedger.reserved_cost_usd,
        ),
        else_=_ZERO_USD,
    )


class BudgetPolicyEnforcer:
    """PostgreSQL 16 ACID two-phase budget enforcer obeying BudgetEnforcerPort."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        allow_paid_inference: bool = False,
        env_daily_budget_usd: Decimal = _ZERO_USD,
        env_per_job_max_cost_usd: Decimal = _ZERO_USD,
    ) -> None:
        self._session_factory = session_factory
        self._allow_paid_inference = allow_paid_inference
        self._env_daily_budget_usd = env_daily_budget_usd
        self._env_per_job_max_cost_usd = env_per_job_max_cost_usd

    @classmethod
    def from_settings(
        cls,
        session_factory: sessionmaker[Session],
        settings: PlatformSettings,
    ) -> BudgetPolicyEnforcer:
        return cls(
            session_factory=session_factory,
            allow_paid_inference=settings.allow_paid_inference,
            env_daily_budget_usd=settings.daily_budget_usd,
            env_per_job_max_cost_usd=settings.per_job_max_cost_usd,
        )

    def _validate_policy_and_worst_case(
        self,
        *,
        profile: ModelProfile,
        estimated_input_tokens: int,
        max_output_tokens: int | None,
    ) -> Decimal:
        out_tokens = profile.max_output_tokens if max_output_tokens is None else max_output_tokens
        if profile.is_paid_tier and not self._allow_paid_inference:
            msg = (
                f"Paid inference blocked for profile '{profile.profile_name}' "
                "(ALLOW_PAID_INFERENCE=false)."
            )
            raise BudgetEnforcementError(
                msg,
                context={"profile_name": profile.profile_name, "provider": profile.provider},
            )
        return profile.estimate_cost_usd(
            input_tokens=estimated_input_tokens,
            output_tokens=out_tokens,
        )

    def _load_reservation_for_update(
        self,
        session: Session,
        reservation: BudgetReservation,
    ) -> ModelUsageLedger:
        ledger = session.scalar(
            select(ModelUsageLedger)
            .where(
                ModelUsageLedger.id == reservation.reservation_id,
                ModelUsageLedger.workspace_id == reservation.workspace_id,
            )
            .with_for_update()
        )
        if ledger is None or ledger.production_run_id != reservation.production_run_id:
            msg = (
                f"Budget reservation not found for workspace/run scope: "
                f"{reservation.reservation_id}"
            )
            raise LookupError(msg)
        return ledger

    def _increment_run_cost(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        delta_usd: Decimal,
    ) -> None:
        if production_run_id is None or delta_usd <= _ZERO_USD:
            return
        run = session.scalar(
            select(ProductionRun)
            .where(
                ProductionRun.workspace_id == workspace_id,
                ProductionRun.id == production_run_id,
            )
            .with_for_update()
        )
        if run is not None:
            run.total_cost_usd = Decimal(str(run.total_cost_usd)) + delta_usd

    def reserve_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        profile: ModelProfile,
        prompt_hash: str,
        estimated_input_tokens: int,
        max_output_tokens: int | None = None,
    ) -> BudgetReservation:
        """Lock Workspace row FOR UPDATE, verify daily & per-job caps, and record RESERVED hold."""
        worst_case_cost = self._validate_policy_and_worst_case(
            profile=profile,
            estimated_input_tokens=estimated_input_tokens,
            max_output_tokens=max_output_tokens,
        )

        # Serialize all concurrent reservations for this workspace.
        workspace = session.scalar(
            select(Workspace).where(Workspace.id == workspace_id).with_for_update()
        )
        if workspace is None:
            msg = f"Workspace not found for budget reservation: {workspace_id}"
            raise LookupError(msg)

        if profile.is_paid_tier:
            effective_daily_cap = min(self._env_daily_budget_usd, workspace.daily_budget_usd)
            effective_per_job_cap = min(
                self._env_per_job_max_cost_usd, workspace.per_job_max_cost_usd
            )

            if effective_daily_cap <= _ZERO_USD:
                msg = (
                    f"Paid inference blocked: effective daily budget is $0.00 "
                    f"for workspace {workspace_id}."
                )
                raise BudgetEnforcementError(msg, context={"workspace_id": str(workspace_id)})

            if effective_per_job_cap <= _ZERO_USD or worst_case_cost > effective_per_job_cap:
                msg = (
                    f"Paid call worst-case cost (${worst_case_cost}) exceeds per-job cap "
                    f"(${effective_per_job_cap})."
                )
                raise BudgetEnforcementError(
                    msg,
                    context={
                        "workspace_id": str(workspace_id),
                        "worst_case_cost_usd": str(worst_case_cost),
                        "per_job_cap_usd": str(effective_per_job_cap),
                    },
                )

            utc_day_start = func.timezone(
                "UTC",
                func.date_trunc("day", func.timezone("UTC", func.clock_timestamp())),
            )
            cost_expr = _effective_ledger_cost_expr()

            daily_committed = session.scalar(
                select(func.coalesce(func.sum(cost_expr), _ZERO_USD)).where(
                    ModelUsageLedger.workspace_id == workspace_id,
                    ModelUsageLedger.is_paid_tier.is_(True),
                    ModelUsageLedger.created_at >= utc_day_start,
                )
            )
            daily_total = Decimal(str(daily_committed or _ZERO_USD))
            if daily_total + worst_case_cost > effective_daily_cap:
                msg = (
                    f"Daily budget cap exceeded: committed=${daily_total} + "
                    f"reserved=${worst_case_cost} > cap=${effective_daily_cap}."
                )
                raise BudgetEnforcementError(
                    msg,
                    context={
                        "workspace_id": str(workspace_id),
                        "daily_committed_usd": str(daily_total),
                        "requested_reserve_usd": str(worst_case_cost),
                        "daily_cap_usd": str(effective_daily_cap),
                    },
                )

            if production_run_id is not None:
                run_committed = session.scalar(
                    select(func.coalesce(func.sum(cost_expr), _ZERO_USD)).where(
                        ModelUsageLedger.workspace_id == workspace_id,
                        ModelUsageLedger.production_run_id == production_run_id,
                        ModelUsageLedger.is_paid_tier.is_(True),
                    )
                )
                run_total = Decimal(str(run_committed or _ZERO_USD))
                if run_total + worst_case_cost > effective_per_job_cap:
                    msg = (
                        f"Per-job budget cap exceeded for run {production_run_id}: "
                        f"committed=${run_total} + reserved=${worst_case_cost} > "
                        f"cap=${effective_per_job_cap}."
                    )
                    raise BudgetEnforcementError(
                        msg,
                        context={
                            "production_run_id": str(production_run_id),
                            "run_committed_usd": str(run_total),
                            "per_job_cap_usd": str(effective_per_job_cap),
                        },
                    )

        reservation_id = uuid.uuid4()
        ledger = ModelUsageLedger(
            id=reservation_id,
            workspace_id=workspace_id,
            production_run_id=production_run_id,
            provider=profile.provider,
            model_name=profile.model_name,
            is_paid_tier=profile.is_paid_tier,
            prompt_hash=prompt_hash,
            input_tokens=0,
            output_tokens=0,
            latency_ms=0,
            reserved_cost_usd=worst_case_cost,
            cost_usd=_ZERO_USD,
            status=UsageLedgerStatus.RESERVED.value,
        )
        session.add(ledger)
        session.flush()

        with bind_log_context(
            workspace_id=workspace_id,
            production_run_id=production_run_id,
        ):
            logger.info(
                "budget_reserved",
                reservation_id=str(reservation_id),
                provider=profile.provider,
                model_name=profile.model_name,
                is_paid_tier=profile.is_paid_tier,
                reserved_cost_usd=str(worst_case_cost),
            )

        return BudgetReservation(
            reservation_id=reservation_id,
            workspace_id=workspace_id,
            production_run_id=production_run_id,
            provider=profile.provider,
            model_name=profile.model_name,
            is_paid_tier=profile.is_paid_tier,
            prompt_hash=prompt_hash,
            reserved_cost_usd=worst_case_cost,
        )

    def reserve(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        profile: ModelProfile,
        prompt_hash: str,
        estimated_input_tokens: int,
        max_output_tokens: int | None = None,
    ) -> BudgetReservation:
        # Fast fail-closed check before acquiring any DB connection when paid calls are disabled.
        self._validate_policy_and_worst_case(
            profile=profile,
            estimated_input_tokens=estimated_input_tokens,
            max_output_tokens=max_output_tokens,
        )
        with session_scope(self._session_factory) as session:
            return self.reserve_in_session(
                session,
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                profile=profile,
                prompt_hash=prompt_hash,
                estimated_input_tokens=estimated_input_tokens,
                max_output_tokens=max_output_tokens,
            )

    def settle_success(
        self,
        reservation: BudgetReservation,
        *,
        usage: LLMUsage,
        profile: ModelProfile,
    ) -> Decimal:
        actual_cost = profile.estimate_cost_usd(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )
        with session_scope(self._session_factory) as session:
            ledger = self._load_reservation_for_update(session, reservation)
            if ledger.status == UsageLedgerStatus.SETTLED.value:
                return Decimal(str(ledger.cost_usd))
            if ledger.status != UsageLedgerStatus.RESERVED.value:
                msg = (
                    f"Cannot settle reservation {reservation.reservation_id} as SETTLED "
                    f"from terminal status '{ledger.status}'."
                )
                raise BudgetEnforcementError(
                    msg,
                    context={
                        "reservation_id": str(reservation.reservation_id),
                        "status": ledger.status,
                    },
                )

            ledger.input_tokens = usage.input_tokens
            ledger.output_tokens = usage.output_tokens
            ledger.latency_ms = usage.latency_ms
            ledger.cost_usd = actual_cost
            ledger.status = UsageLedgerStatus.SETTLED.value
            self._increment_run_cost(
                session,
                workspace_id=reservation.workspace_id,
                production_run_id=reservation.production_run_id,
                delta_usd=actual_cost,
            )

        with bind_log_context(
            workspace_id=reservation.workspace_id,
            production_run_id=reservation.production_run_id,
        ):
            logger.info(
                "budget_settled",
                reservation_id=str(reservation.reservation_id),
                provider=profile.provider,
                model_name=profile.model_name,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                latency_ms=usage.latency_ms,
                actual_cost_usd=str(actual_cost),
            )
        return actual_cost

    def settle_zero_cost_failure(
        self,
        reservation: BudgetReservation,
        *,
        latency_ms: int = 0,
    ) -> None:
        with session_scope(self._session_factory) as session:
            ledger = self._load_reservation_for_update(session, reservation)
            if ledger.status == UsageLedgerStatus.FAILED_ZERO_COST.value:
                return
            if ledger.status != UsageLedgerStatus.RESERVED.value:
                msg = (
                    f"Cannot release reservation {reservation.reservation_id} as FAILED_ZERO_COST "
                    f"from terminal status '{ledger.status}'."
                )
                raise BudgetEnforcementError(
                    msg,
                    context={
                        "reservation_id": str(reservation.reservation_id),
                        "status": ledger.status,
                    },
                )
            ledger.latency_ms = max(0, latency_ms)
            ledger.cost_usd = _ZERO_USD
            ledger.status = UsageLedgerStatus.FAILED_ZERO_COST.value

        with bind_log_context(
            workspace_id=reservation.workspace_id,
            production_run_id=reservation.production_run_id,
        ):
            logger.info(
                "budget_released_zero_cost",
                reservation_id=str(reservation.reservation_id),
                latency_ms=max(0, latency_ms),
            )

    def settle_timeout_unreconciled(
        self,
        reservation: BudgetReservation,
        *,
        latency_ms: int = 0,
    ) -> Decimal:
        with session_scope(self._session_factory) as session:
            ledger = self._load_reservation_for_update(session, reservation)
            if ledger.status == UsageLedgerStatus.TIMEOUT_UNRECONCILED.value:
                return Decimal(str(ledger.cost_usd))
            if ledger.status != UsageLedgerStatus.RESERVED.value:
                msg = (
                    f"Cannot mark reservation {reservation.reservation_id} as TIMEOUT_UNRECONCILED "
                    f"from terminal status '{ledger.status}'."
                )
                raise BudgetEnforcementError(
                    msg,
                    context={
                        "reservation_id": str(reservation.reservation_id),
                        "status": ledger.status,
                    },
                )
            locked_cost = Decimal(str(ledger.reserved_cost_usd))
            ledger.latency_ms = max(0, latency_ms)
            ledger.cost_usd = locked_cost
            ledger.status = UsageLedgerStatus.TIMEOUT_UNRECONCILED.value
            self._increment_run_cost(
                session,
                workspace_id=reservation.workspace_id,
                production_run_id=reservation.production_run_id,
                delta_usd=locked_cost,
            )

        with bind_log_context(
            workspace_id=reservation.workspace_id,
            production_run_id=reservation.production_run_id,
        ):
            logger.warning(
                "budget_timeout_locked",
                reservation_id=str(reservation.reservation_id),
                locked_cost_usd=str(locked_cost),
                latency_ms=max(0, latency_ms),
            )
        return locked_cost

    def reconcile_stale_reservations(self, *, max_age_seconds: int = 600) -> int:
        """Conservatively lock orphaned RESERVED holds older than `max_age_seconds`."""
        if max_age_seconds < 1:
            msg = f"max_age_seconds must be >= 1, got {max_age_seconds}."
            raise ValueError(msg)

        reconciled = 0
        with session_scope(self._session_factory) as session:
            db_now = session.scalar(select(func.clock_timestamp()))
            if not isinstance(db_now, datetime):
                msg = "PostgreSQL did not return a valid datetime for clock_timestamp()."
                raise RuntimeError(msg)
            cutoff = db_now - timedelta(seconds=max_age_seconds)
            stmt = (
                select(ModelUsageLedger)
                .where(
                    ModelUsageLedger.status == UsageLedgerStatus.RESERVED.value,
                    ModelUsageLedger.created_at <= cutoff,
                )
                .with_for_update(skip_locked=True)
            )
            for ledger in session.scalars(stmt):
                locked_cost = Decimal(str(ledger.reserved_cost_usd))
                ledger.cost_usd = locked_cost
                ledger.status = UsageLedgerStatus.TIMEOUT_UNRECONCILED.value
                self._increment_run_cost(
                    session,
                    workspace_id=ledger.workspace_id,
                    production_run_id=ledger.production_run_id,
                    delta_usd=locked_cost,
                )
                reconciled += 1
        if reconciled > 0:
            logger.warning(
                "stale_budget_reservations_reconciled",
                reconciled_count=reconciled,
                max_age_seconds=max_age_seconds,
            )
        return reconciled


@dataclass
class _MemoryLedgerEntry:
    workspace_id: uuid.UUID
    production_run_id: uuid.UUID | None
    is_paid_tier: bool
    reserved_cost_usd: Decimal
    cost_usd: Decimal
    status: UsageLedgerStatus


class InMemoryBudgetPolicyEnforcer:
    """Thread-safe in-memory BudgetEnforcerPort for zero-DB unit tests and local benchmark CLI."""

    def __init__(
        self,
        *,
        allow_paid_inference: bool = False,
        daily_budget_usd: Decimal = _ZERO_USD,
        per_job_max_cost_usd: Decimal = _ZERO_USD,
    ) -> None:
        self._allow_paid_inference = allow_paid_inference
        self._daily_budget_usd = daily_budget_usd
        self._per_job_max_cost_usd = per_job_max_cost_usd
        self._lock = threading.Lock()
        self._entries: dict[uuid.UUID, _MemoryLedgerEntry] = {}

    def _entry_effective_cost(self, entry: _MemoryLedgerEntry) -> Decimal:
        if entry.status == UsageLedgerStatus.SETTLED:
            return entry.cost_usd
        if entry.status in {UsageLedgerStatus.RESERVED, UsageLedgerStatus.TIMEOUT_UNRECONCILED}:
            return entry.reserved_cost_usd
        return _ZERO_USD

    def _get_entry_locked(self, reservation: BudgetReservation) -> _MemoryLedgerEntry:
        entry = self._entries.get(reservation.reservation_id)
        if (
            entry is None
            or entry.workspace_id != reservation.workspace_id
            or entry.production_run_id != reservation.production_run_id
        ):
            msg = (
                f"Budget reservation not found for workspace/run scope: "
                f"{reservation.reservation_id}"
            )
            raise LookupError(msg)
        return entry

    def total_committed_usd(self, workspace_id: uuid.UUID) -> Decimal:
        with self._lock:
            return sum(
                (
                    self._entry_effective_cost(e)
                    for e in self._entries.values()
                    if e.workspace_id == workspace_id and e.is_paid_tier
                ),
                start=_ZERO_USD,
            )

    def reserve(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        profile: ModelProfile,
        prompt_hash: str,
        estimated_input_tokens: int,
        max_output_tokens: int | None = None,
    ) -> BudgetReservation:
        out_tokens = profile.max_output_tokens if max_output_tokens is None else max_output_tokens
        if profile.is_paid_tier and not self._allow_paid_inference:
            msg = (
                f"Paid inference blocked for profile '{profile.profile_name}' "
                "(ALLOW_PAID_INFERENCE=false)."
            )
            raise BudgetEnforcementError(msg, context={"profile_name": profile.profile_name})

        worst_case_cost = profile.estimate_cost_usd(
            input_tokens=estimated_input_tokens,
            output_tokens=out_tokens,
        )

        with self._lock:
            if profile.is_paid_tier:
                if self._daily_budget_usd <= _ZERO_USD:
                    msg = "Paid inference blocked: daily budget is $0.00."
                    raise BudgetEnforcementError(msg)
                if (
                    self._per_job_max_cost_usd <= _ZERO_USD
                    or worst_case_cost > self._per_job_max_cost_usd
                ):
                    msg = (
                        f"Paid call worst-case cost (${worst_case_cost}) exceeds per-job cap "
                        f"(${self._per_job_max_cost_usd})."
                    )
                    raise BudgetEnforcementError(msg)

                ws_committed = sum(
                    (
                        self._entry_effective_cost(e)
                        for e in self._entries.values()
                        if e.workspace_id == workspace_id and e.is_paid_tier
                    ),
                    start=_ZERO_USD,
                )
                if ws_committed + worst_case_cost > self._daily_budget_usd:
                    msg = (
                        f"Daily budget cap exceeded: committed=${ws_committed} + "
                        f"reserved=${worst_case_cost} > cap=${self._daily_budget_usd}."
                    )
                    raise BudgetEnforcementError(msg)

                if production_run_id is not None:
                    run_committed = sum(
                        (
                            self._entry_effective_cost(e)
                            for e in self._entries.values()
                            if e.workspace_id == workspace_id
                            and e.production_run_id == production_run_id
                            and e.is_paid_tier
                        ),
                        start=_ZERO_USD,
                    )
                    if run_committed + worst_case_cost > self._per_job_max_cost_usd:
                        msg = (
                            f"Per-job budget cap exceeded: committed=${run_committed} + "
                            f"reserved=${worst_case_cost} > cap=${self._per_job_max_cost_usd}."
                        )
                        raise BudgetEnforcementError(msg)

            res_id = uuid.uuid4()
            self._entries[res_id] = _MemoryLedgerEntry(
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                is_paid_tier=profile.is_paid_tier,
                reserved_cost_usd=worst_case_cost,
                cost_usd=_ZERO_USD,
                status=UsageLedgerStatus.RESERVED,
            )

        with bind_log_context(workspace_id=workspace_id, production_run_id=production_run_id):
            logger.info(
                "budget_reserved",
                reservation_id=str(res_id),
                provider=profile.provider,
                model_name=profile.model_name,
                is_paid_tier=profile.is_paid_tier,
                reserved_cost_usd=str(worst_case_cost),
            )

        return BudgetReservation(
            reservation_id=res_id,
            workspace_id=workspace_id,
            production_run_id=production_run_id,
            provider=profile.provider,
            model_name=profile.model_name,
            is_paid_tier=profile.is_paid_tier,
            prompt_hash=prompt_hash,
            reserved_cost_usd=worst_case_cost,
        )

    def settle_success(
        self,
        reservation: BudgetReservation,
        *,
        usage: LLMUsage,
        profile: ModelProfile,
    ) -> Decimal:
        actual_cost = profile.estimate_cost_usd(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )
        with self._lock:
            entry = self._get_entry_locked(reservation)
            if entry.status == UsageLedgerStatus.SETTLED:
                return entry.cost_usd
            if entry.status != UsageLedgerStatus.RESERVED:
                msg = (
                    f"Cannot settle reservation {reservation.reservation_id} as SETTLED "
                    f"from terminal status '{entry.status.value}'."
                )
                raise BudgetEnforcementError(msg)
            entry.cost_usd = actual_cost
            entry.status = UsageLedgerStatus.SETTLED

        with bind_log_context(
            workspace_id=reservation.workspace_id,
            production_run_id=reservation.production_run_id,
        ):
            logger.info(
                "budget_settled",
                reservation_id=str(reservation.reservation_id),
                provider=profile.provider,
                model_name=profile.model_name,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                actual_cost_usd=str(actual_cost),
            )
        return actual_cost

    def settle_zero_cost_failure(
        self,
        reservation: BudgetReservation,
        *,
        latency_ms: int = 0,
    ) -> None:
        _ = latency_ms
        with self._lock:
            entry = self._get_entry_locked(reservation)
            if entry.status == UsageLedgerStatus.FAILED_ZERO_COST:
                return
            if entry.status != UsageLedgerStatus.RESERVED:
                msg = (
                    f"Cannot release reservation {reservation.reservation_id} as FAILED_ZERO_COST "
                    f"from terminal status '{entry.status.value}'."
                )
                raise BudgetEnforcementError(msg)
            entry.cost_usd = _ZERO_USD
            entry.status = UsageLedgerStatus.FAILED_ZERO_COST

        with bind_log_context(
            workspace_id=reservation.workspace_id,
            production_run_id=reservation.production_run_id,
        ):
            logger.info(
                "budget_released_zero_cost",
                reservation_id=str(reservation.reservation_id),
            )

    def settle_timeout_unreconciled(
        self,
        reservation: BudgetReservation,
        *,
        latency_ms: int = 0,
    ) -> Decimal:
        _ = latency_ms
        with self._lock:
            entry = self._get_entry_locked(reservation)
            if entry.status == UsageLedgerStatus.TIMEOUT_UNRECONCILED:
                return entry.cost_usd
            if entry.status != UsageLedgerStatus.RESERVED:
                msg = (
                    f"Cannot mark reservation {reservation.reservation_id} as TIMEOUT_UNRECONCILED "
                    f"from terminal status '{entry.status.value}'."
                )
                raise BudgetEnforcementError(msg)
            entry.cost_usd = entry.reserved_cost_usd
            entry.status = UsageLedgerStatus.TIMEOUT_UNRECONCILED
            locked = entry.reserved_cost_usd

        with bind_log_context(
            workspace_id=reservation.workspace_id,
            production_run_id=reservation.production_run_id,
        ):
            logger.warning(
                "budget_timeout_locked",
                reservation_id=str(reservation.reservation_id),
                locked_cost_usd=str(locked),
            )
        return locked
