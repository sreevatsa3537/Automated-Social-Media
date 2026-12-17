"""Unit and security tests for Phase 2 BudgetPolicyEnforcer and ModelProfile pricing safety."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.core.errors import BudgetEnforcementError
from media_platform.ports.llm import LLMUsage, ModelProfile, ModelProfileRegistry

PAID_PROFILE = ModelProfile(
    profile_name="paid_fast",
    provider="gemini",
    model_name="gemini-2.5-flash",
    is_paid_tier=True,
    input_cost_per_1m_usd=Decimal("10.000000"),
    output_cost_per_1m_usd=Decimal("40.000000"),
    max_output_tokens=10000,
)

FREE_PROFILE = ModelProfile(
    profile_name="mock_dev",
    provider="mock",
    model_name="deterministic-mock-v1",
    is_paid_tier=False,
    input_cost_per_1m_usd=Decimal("0.000000"),
    output_cost_per_1m_usd=Decimal("0.000000"),
    max_output_tokens=2048,
)


def test_model_profiles_yaml_loads_and_resolves_fallback_chains() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    registry = ModelProfileRegistry.from_yaml(repo_root / "config" / "model_profiles.yaml")

    assert "mock_dev" in registry.list_names()
    assert "gemini_flash_paid" in registry.list_names()

    free_chain = registry.resolve_chain("gemini_free")
    assert [p.profile_name for p in free_chain] == ["gemini_free", "local_ollama"]

    with pytest.raises(BudgetEnforcementError, match="Unknown model profile"):
        registry.get("nonexistent_model")


def test_free_tier_rejects_nonzero_pricing_and_paid_unknown_pricing_fails_closed() -> None:
    with pytest.raises(ValidationError, match="Free-tier profile"):
        ModelProfile(
            profile_name="bad_free",
            provider="mock",
            model_name="m1",
            is_paid_tier=False,
            input_cost_per_1m_usd=Decimal("0.10"),
        )

    unknown_paid = ModelProfile(
        profile_name="mystery_paid",
        provider="openai_compat",
        model_name="mystery-1",
        is_paid_tier=True,
        input_cost_per_1m_usd=None,
        output_cost_per_1m_usd=None,
    )
    enforcer = InMemoryBudgetPolicyEnforcer(
        allow_paid_inference=True,
        daily_budget_usd=Decimal("10.00"),
        per_job_max_cost_usd=Decimal("5.00"),
    )
    with pytest.raises(BudgetEnforcementError, match="Unknown pricing"):
        enforcer.reserve(
            workspace_id=uuid.uuid4(),
            production_run_id=None,
            profile=unknown_paid,
            prompt_hash="a" * 64,
            estimated_input_tokens=100,
        )


def test_paid_inference_disabled_blocks_paid_but_allows_free() -> None:
    ws_id = uuid.uuid4()
    enforcer = InMemoryBudgetPolicyEnforcer(
        allow_paid_inference=False,
        daily_budget_usd=Decimal("5.00"),
        per_job_max_cost_usd=Decimal("1.00"),
    )

    free_res = enforcer.reserve(
        workspace_id=ws_id,
        production_run_id=None,
        profile=FREE_PROFILE,
        prompt_hash="a" * 64,
        estimated_input_tokens=500,
    )
    assert free_res.reserved_cost_usd == Decimal("0.000000")

    with pytest.raises(BudgetEnforcementError, match="ALLOW_PAID_INFERENCE=false"):
        enforcer.reserve(
            workspace_id=ws_id,
            production_run_id=None,
            profile=PAID_PROFILE,
            prompt_hash="b" * 64,
            estimated_input_tokens=500,
        )


def test_zero_budget_and_per_job_cap_block_paid_calls() -> None:
    ws_id = uuid.uuid4()
    zero_enforcer = InMemoryBudgetPolicyEnforcer(
        allow_paid_inference=True,
        daily_budget_usd=Decimal("0.00"),
        per_job_max_cost_usd=Decimal("1.00"),
    )
    with pytest.raises(BudgetEnforcementError, match=r"daily budget is \$0\.00"):
        zero_enforcer.reserve(
            workspace_id=ws_id,
            production_run_id=None,
            profile=PAID_PROFILE,
            prompt_hash="a" * 64,
            estimated_input_tokens=100,
            max_output_tokens=100,
        )

    tight_job = InMemoryBudgetPolicyEnforcer(
        allow_paid_inference=True,
        daily_budget_usd=Decimal("10.00"),
        per_job_max_cost_usd=Decimal("0.10"),
    )
    # 10,000 output tokens at $40/1M = $0.40 > $0.10 per-job cap
    with pytest.raises(BudgetEnforcementError, match="exceeds per-job cap"):
        tight_job.reserve(
            workspace_id=ws_id,
            production_run_id=uuid.uuid4(),
            profile=PAID_PROFILE,
            prompt_hash="a" * 64,
            estimated_input_tokens=0,
            max_output_tokens=10000,
        )


def test_concurrent_reservations_never_exceed_daily_cap() -> None:
    ws_id = uuid.uuid4()
    enforcer = InMemoryBudgetPolicyEnforcer(
        allow_paid_inference=True,
        daily_budget_usd=Decimal("1.000000"),
        per_job_max_cost_usd=Decimal("1.000000"),
    )

    def _attempt(idx: int) -> bool:
        try:
            enforcer.reserve(
                workspace_id=ws_id,
                production_run_id=None,
                profile=PAID_PROFILE,
                prompt_hash=f"{idx:064x}",
                estimated_input_tokens=0,
                max_output_tokens=10000,
            )
        except BudgetEnforcementError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_attempt, range(6)))

    assert outcomes.count(True) == 2
    assert outcomes.count(False) == 4
    assert enforcer.total_committed_usd(ws_id) == Decimal("0.800000")


def test_timeout_keeps_conservative_hold_while_zero_cost_failure_releases_budget() -> None:
    ws_id = uuid.uuid4()
    enforcer = InMemoryBudgetPolicyEnforcer(
        allow_paid_inference=True,
        daily_budget_usd=Decimal("0.500000"),
        per_job_max_cost_usd=Decimal("0.500000"),
    )

    res1 = enforcer.reserve(
        workspace_id=ws_id,
        production_run_id=None,
        profile=PAID_PROFILE,
        prompt_hash="1" * 64,
        estimated_input_tokens=0,
        max_output_tokens=10000,  # $0.40
    )
    enforcer.settle_zero_cost_failure(res1, latency_ms=120)
    assert enforcer.total_committed_usd(ws_id) == Decimal("0.000000")

    res2 = enforcer.reserve(
        workspace_id=ws_id,
        production_run_id=None,
        profile=PAID_PROFILE,
        prompt_hash="2" * 64,
        estimated_input_tokens=0,
        max_output_tokens=10000,  # $0.40
    )
    locked = enforcer.settle_timeout_unreconciled(res2, latency_ms=30000)
    assert locked == Decimal("0.400000")
    assert enforcer.total_committed_usd(ws_id) == Decimal("0.400000")

    with pytest.raises(BudgetEnforcementError, match="Daily budget cap exceeded"):
        enforcer.reserve(
            workspace_id=ws_id,
            production_run_id=None,
            profile=PAID_PROFILE,
            prompt_hash="3" * 64,
            estimated_input_tokens=0,
            max_output_tokens=10000,
        )

    res4 = enforcer.reserve(
        workspace_id=ws_id,
        production_run_id=None,
        profile=PAID_PROFILE,
        prompt_hash="4" * 64,
        estimated_input_tokens=0,
        max_output_tokens=1000,  # $0.04
    )
    settled = enforcer.settle_success(
        res4,
        usage=LLMUsage(input_tokens=500, output_tokens=250, latency_ms=50),
        profile=PAID_PROFILE,
    )
    assert settled == Decimal("0.015000")
    assert enforcer.total_committed_usd(ws_id) == Decimal("0.415000")


def test_settlement_is_idempotent_blocks_downgrades_and_enforces_workspace_scope() -> None:
    ws1, ws2 = uuid.uuid4(), uuid.uuid4()
    run_id = uuid.uuid4()
    enforcer = InMemoryBudgetPolicyEnforcer(
        allow_paid_inference=True,
        daily_budget_usd=Decimal("1.000000"),
        per_job_max_cost_usd=Decimal("1.000000"),
    )

    res = enforcer.reserve(
        workspace_id=ws1,
        production_run_id=run_id,
        profile=PAID_PROFILE,
        prompt_hash="a" * 64,
        estimated_input_tokens=0,
        max_output_tokens=1000,
    )

    # Cross-workspace or wrong-run settlement fails closed
    wrong_ws = res.model_copy(update={"workspace_id": ws2})
    with pytest.raises(LookupError):
        enforcer.settle_success(
            wrong_ws,
            usage=LLMUsage(input_tokens=100, output_tokens=100, latency_ms=10),
            profile=PAID_PROFILE,
        )

    # Settle success once, then repeat -> idempotent, returns original settled cost
    first_cost = enforcer.settle_success(
        res,
        usage=LLMUsage(input_tokens=500, output_tokens=250, latency_ms=10),
        profile=PAID_PROFILE,
    )
    repeat_cost = enforcer.settle_success(
        res,
        usage=LLMUsage(input_tokens=9999, output_tokens=9999, latency_ms=10),
        profile=PAID_PROFILE,
    )
    assert first_cost == Decimal("0.015000")
    assert repeat_cost == first_cost
    assert enforcer.total_committed_usd(ws1) == first_cost

    # Attempting to wipe a SETTLED reservation to zero-cost or timeout MUST fail closed
    with pytest.raises(BudgetEnforcementError, match="terminal status 'SETTLED'"):
        enforcer.settle_zero_cost_failure(res)
    with pytest.raises(BudgetEnforcementError, match="terminal status 'SETTLED'"):
        enforcer.settle_timeout_unreconciled(res)
