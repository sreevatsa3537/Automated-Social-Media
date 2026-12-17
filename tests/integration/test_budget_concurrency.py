"""PostgreSQL 16 integration tests for atomic concurrent two-phase BudgetPolicyEnforcer."""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from media_platform.control.budget import BudgetPolicyEnforcer
from media_platform.core.errors import BudgetEnforcementError
from media_platform.db.models.core import (
    Channel,
    ModelUsageLedger,
    ProductionRun,
    UsageLedgerStatus,
    Workspace,
)
from media_platform.db.session import session_scope
from media_platform.ports.llm import BudgetReservation, LLMUsage, ModelProfile

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with PostgreSQL 16 running to execute.",
    ),
]

PAID_TEST_PROFILE = ModelProfile(
    profile_name="paid_test",
    provider="gemini",
    model_name="gemini-2.5-flash",
    is_paid_tier=True,
    input_cost_per_1m_usd=Decimal("10.000000"),
    output_cost_per_1m_usd=Decimal("40.000000"),
    max_output_tokens=10000,  # $0.40 worst-case per call
)


def test_postgres_concurrent_budget_reservations_enforce_workspace_and_run_caps(
    pg_session_factory: sessionmaker[Session],
) -> None:
    ws_id = uuid.uuid4()
    other_ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    run_id = uuid.uuid4()

    with session_scope(pg_session_factory) as session:
        session.add_all(
            [
                Workspace(
                    id=ws_id,
                    slug=f"budget-ws-{ws_id.hex[:8]}",
                    name="Budget Test WS",
                    daily_budget_usd=Decimal("1.000000"),
                    per_job_max_cost_usd=Decimal("1.000000"),
                ),
                Workspace(
                    id=other_ws_id,
                    slug=f"other-ws-{other_ws_id.hex[:8]}",
                    name="Other WS",
                    daily_budget_usd=Decimal("1.000000"),
                    per_job_max_cost_usd=Decimal("1.000000"),
                ),
            ]
        )
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="ch", name="Ch"))
        session.flush()
        session.add(
            ProductionRun(id=run_id, workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION")
        )

    enforcer = BudgetPolicyEnforcer(
        session_factory=pg_session_factory,
        allow_paid_inference=True,
        env_daily_budget_usd=Decimal("1.000000"),
        env_per_job_max_cost_usd=Decimal("1.000000"),
    )

    # 6 concurrent workers each attempt a $0.40 reservation against a $1.00 cap -> strictly 2 succeed
    def _reserve_once(idx: int) -> uuid.UUID | None:
        try:
            res = enforcer.reserve(
                workspace_id=ws_id,
                production_run_id=run_id,
                profile=PAID_TEST_PROFILE,
                prompt_hash=f"{idx:064x}",
                estimated_input_tokens=0,
                max_output_tokens=10000,
            )
        except BudgetEnforcementError:
            return None
        return res.reservation_id

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_reserve_once, range(6)))

    granted = [r for r in results if r is not None]
    assert len(granted) == 2

    with session_scope(pg_session_factory) as session:
        rows = list(
            session.scalars(
                select(ModelUsageLedger).where(ModelUsageLedger.workspace_id == ws_id)
            )
        )
        assert len(rows) == 2
        assert all(r.status == UsageLedgerStatus.RESERVED.value for r in rows)

    first_res = enforcer.reserve(
        workspace_id=ws_id,
        production_run_id=run_id,
        profile=ModelProfile(
            profile_name="free_mock",
            provider="mock",
            model_name="m1",
            is_paid_tier=False,
        ),
        prompt_hash="f" * 64,
        estimated_input_tokens=10,
    )
    assert first_res.reserved_cost_usd == Decimal("0.000000")

    res0 = BudgetReservation(
        reservation_id=granted[0],
        workspace_id=ws_id,
        production_run_id=run_id,
        provider="gemini",
        model_name="gemini-2.5-flash",
        is_paid_tier=True,
        prompt_hash="0" * 64,
        reserved_cost_usd=Decimal("0.400000"),
    )
    res1 = BudgetReservation(
        reservation_id=granted[1],
        workspace_id=ws_id,
        production_run_id=run_id,
        provider="gemini",
        model_name="gemini-2.5-flash",
        is_paid_tier=True,
        prompt_hash="1" * 64,
        reserved_cost_usd=Decimal("0.400000"),
    )

    # Cross-workspace settlement MUST fail closed
    with pytest.raises(LookupError):
        enforcer.settle_success(
            res0.model_copy(update={"workspace_id": other_ws_id}),
            usage=LLMUsage(input_tokens=1000, output_tokens=1000, latency_ms=250),
            profile=PAID_TEST_PROFILE,
        )

    # Settle res0 ($0.05) twice -> idempotent, never double-bills ProductionRun.total_cost_usd
    c1 = enforcer.settle_success(
        res0,
        usage=LLMUsage(input_tokens=1000, output_tokens=1000, latency_ms=250),
        profile=PAID_TEST_PROFILE,
    )
    c2 = enforcer.settle_success(
        res0,
        usage=LLMUsage(input_tokens=9999, output_tokens=9999, latency_ms=250),
        profile=PAID_TEST_PROFILE,
    )
    assert c1 == Decimal("0.050000")
    assert c2 == Decimal("0.050000")

    # Cannot downgrade a SETTLED reservation to zero-cost
    with pytest.raises(BudgetEnforcementError, match="terminal status 'SETTLED'"):
        enforcer.settle_zero_cost_failure(res0)

    # Settle res1 as TIMEOUT_UNRECONCILED ($0.40 conservatively added to ProductionRun)
    t1 = enforcer.settle_timeout_unreconciled(res1, latency_ms=30000)
    t2 = enforcer.settle_timeout_unreconciled(res1, latency_ms=30000)
    assert t1 == Decimal("0.400000")
    assert t2 == Decimal("0.400000")

    with session_scope(pg_session_factory) as session:
        run = session.get(ProductionRun, run_id)
        assert run is not None
        assert run.total_cost_usd == Decimal("0.450000")

    # Committed spend is now $0.45 -> one more $0.40 call succeeds ($0.85), next fails ($1.25 > $1.00)
    res_third = enforcer.reserve(
        workspace_id=ws_id,
        production_run_id=run_id,
        profile=PAID_TEST_PROFILE,
        prompt_hash="c" * 64,
        estimated_input_tokens=0,
        max_output_tokens=10000,
    )
    assert res_third.reserved_cost_usd == Decimal("0.400000")

    with pytest.raises(BudgetEnforcementError, match="Daily budget cap exceeded"):
        enforcer.reserve(
            workspace_id=ws_id,
            production_run_id=run_id,
            profile=PAID_TEST_PROFILE,
            prompt_hash="d" * 64,
            estimated_input_tokens=0,
            max_output_tokens=10000,
        )

    # Age res_third to simulate crashed worker leaving orphaned RESERVED hold -> sweeper reconciles
    with session_scope(pg_session_factory) as session:
        session.execute(
            text(
                "UPDATE model_usage_ledger "
                "SET created_at = NOW() - interval '20 minutes' "
                "WHERE id = :rid"
            ),
            {"rid": res_third.reservation_id},
        )
    assert enforcer.reconcile_stale_reservations(max_age_seconds=600) == 1
    with session_scope(pg_session_factory) as session:
        ledger3 = session.get(ModelUsageLedger, res_third.reservation_id)
        run = session.get(ProductionRun, run_id)
        assert ledger3 is not None
        assert ledger3.status == UsageLedgerStatus.TIMEOUT_UNRECONCILED.value
        assert run is not None
        assert run.total_cost_usd == Decimal("0.850000")
