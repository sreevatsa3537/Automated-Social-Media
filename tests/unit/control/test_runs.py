"""Unit tests for ProductionRun state-machine transitions, receipt contract, and budget telemetry."""

from __future__ import annotations

import inspect
import itertools
import json
import uuid
from decimal import Decimal

import pytest
from pydantic import ValidationError

from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.control.runs import (
    ALLOWED_RUN_TRANSITIONS,
    ProductionRunLifecycleService,
    PublicationReceipt,
    is_run_transition_allowed,
    validate_run_transition,
)
from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import configure_logging
from media_platform.db.models.core import ProductionRunStatus
from media_platform.ports.llm import LLMUsage, ModelProfile


def test_production_run_valid_happy_path_transitions() -> None:
    path = [
        ProductionRunStatus.CREATED,
        ProductionRunStatus.SCRIPTING,
        ProductionRunStatus.PRODUCING_ASSETS,
        ProductionRunStatus.RENDERING,
        ProductionRunStatus.QA_CHECK,
        ProductionRunStatus.AWAITING_APPROVAL,
        ProductionRunStatus.APPROVED,
        ProductionRunStatus.PUBLISHED,
    ]
    for src, dst in itertools.pairwise(path):
        assert is_run_transition_allowed(src, dst) is True
        validate_run_transition(src, dst)


def test_production_run_pause_resume_and_rework_transitions() -> None:
    valid_edges = [
        (ProductionRunStatus.CREATED, ProductionRunStatus.PAUSED_BUDGET_LIMIT),
        (ProductionRunStatus.PAUSED_BUDGET_LIMIT, ProductionRunStatus.SCRIPTING),
        (ProductionRunStatus.SCRIPTING, ProductionRunStatus.PAUSED_BUDGET_LIMIT),
        (ProductionRunStatus.PAUSED_BUDGET_LIMIT, ProductionRunStatus.PRODUCING_ASSETS),
        (ProductionRunStatus.QA_CHECK, ProductionRunStatus.RENDERING),
        (ProductionRunStatus.AWAITING_APPROVAL, ProductionRunStatus.SCRIPTING),
        (ProductionRunStatus.AWAITING_APPROVAL, ProductionRunStatus.RENDERING),
        (ProductionRunStatus.APPROVED, ProductionRunStatus.AWAITING_APPROVAL),
        (ProductionRunStatus.FAILED, ProductionRunStatus.SCRIPTING),
        (ProductionRunStatus.FAILED, ProductionRunStatus.RENDERING),
    ]
    for src, dst in valid_edges:
        validate_run_transition(src, dst)


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        (ProductionRunStatus.CREATED, ProductionRunStatus.PUBLISHED),
        (ProductionRunStatus.CREATED, ProductionRunStatus.APPROVED),
        (ProductionRunStatus.SCRIPTING, ProductionRunStatus.PUBLISHED),
        (ProductionRunStatus.AWAITING_APPROVAL, ProductionRunStatus.PUBLISHED),
        (ProductionRunStatus.QA_CHECK, ProductionRunStatus.APPROVED),
        (ProductionRunStatus.FAILED, ProductionRunStatus.APPROVED),
        (ProductionRunStatus.FAILED, ProductionRunStatus.PUBLISHED),
        (ProductionRunStatus.CREATED, ProductionRunStatus.CREATED),
    ],
)
def test_production_run_blocks_illegal_shortcuts(
    src: ProductionRunStatus,
    dst: ProductionRunStatus,
) -> None:
    assert is_run_transition_allowed(src, dst) is False
    with pytest.raises(ValidationGateError, match="Illegal ProductionRun transition"):
        validate_run_transition(src, dst)


def test_published_status_is_strictly_terminal() -> None:
    assert ALLOWED_RUN_TRANSITIONS[ProductionRunStatus.PUBLISHED] == frozenset()
    for target in ProductionRunStatus:
        with pytest.raises(ValidationGateError, match="Illegal ProductionRun transition"):
            validate_run_transition(ProductionRunStatus.PUBLISHED, target)


def test_approval_bypass_parameter_is_removed_from_lifecycle_methods() -> None:
    for method in (
        ProductionRunLifecycleService.transition_run,
        ProductionRunLifecycleService.transition_run_in_session,
    ):
        sig = inspect.signature(method)
        assert "require_active_approval" not in sig.parameters


def test_publication_receipt_validates_supported_platforms_and_required_fields() -> None:
    receipt = PublicationReceipt(
        platform="youtube",
        remote_media_id="dQw4w9WgXcQ",
        idempotency_key="pub-ep1-yt",
        published_url="https://youtube.com/shorts/dQw4w9WgXcQ",
    )
    assert receipt.platform == "youtube"

    with pytest.raises(ValidationError):
        PublicationReceipt(
            platform="tiktok",  # type: ignore[arg-type]
            remote_media_id="abc",
            idempotency_key="key-1",
        )

    with pytest.raises(ValidationError):
        PublicationReceipt(
            platform="instagram",
            remote_media_id="",
            idempotency_key="key-1",
        )


def test_budget_enforcer_emits_structured_json_logs_with_correlation_ids(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging(log_level="INFO", log_format="json")
    enforcer = InMemoryBudgetPolicyEnforcer(
        allow_paid_inference=True,
        daily_budget_usd=Decimal("5.00"),
        per_job_max_cost_usd=Decimal("1.00"),
    )
    profile = ModelProfile(
        profile_name="paid_test",
        provider="gemini",
        model_name="gemini-2.5-flash",
        is_paid_tier=True,
        input_cost_per_1m_usd=Decimal("0.15"),
        output_cost_per_1m_usd=Decimal("0.60"),
        max_output_tokens=1000,
    )
    ws_id = uuid.uuid4()
    run_id = uuid.uuid4()

    res1 = enforcer.reserve(
        workspace_id=ws_id,
        production_run_id=run_id,
        profile=profile,
        prompt_hash="a" * 64,
        estimated_input_tokens=500,
    )
    enforcer.settle_success(
        res1,
        usage=LLMUsage(input_tokens=400, output_tokens=200, latency_ms=55),
        profile=profile,
    )
    res2 = enforcer.reserve(
        workspace_id=ws_id,
        production_run_id=run_id,
        profile=profile,
        prompt_hash="b" * 64,
        estimated_input_tokens=500,
    )
    enforcer.settle_timeout_unreconciled(res2, latency_ms=30000)

    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines() if line]
    events = {entry["event"]: entry for entry in lines}
    assert "budget_reserved" in events
    assert "budget_settled" in events
    assert "budget_timeout_locked" in events
    assert events["budget_settled"]["workspace_id"] == str(ws_id)
    assert events["budget_settled"]["production_run_id"] == str(run_id)
    assert events["budget_settled"]["input_tokens"] == 400
    assert events["budget_settled"]["output_tokens"] == 200
