"""Unit tests for Commit 4B.2: AutonomousFilmOrchestrator contracts and zero-cost invariants."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from pydantic import ValidationError

from media_platform.core.errors import ValidationGateError
from media_platform.db.models.core import ProductionRunStatus
from media_platform.engines.fiction import (
    EpisodeOrchestrationResult,
    derive_orchestration_run_id,
)
from media_platform.ports.llm import ModelProfileRegistry
from media_platform.runtime.container import default_model_profiles_path


def test_derive_orchestration_run_id_is_deterministic_and_workspace_isolated() -> None:
    ws1, ws2 = uuid.uuid4(), uuid.uuid4()
    id1 = derive_orchestration_run_id(workspace_id=ws1, idempotency_key="series:ep1:v1")
    id2 = derive_orchestration_run_id(workspace_id=ws1, idempotency_key="series:ep1:v1")
    id_other_ws = derive_orchestration_run_id(workspace_id=ws2, idempotency_key="series:ep1:v1")
    id_other_key = derive_orchestration_run_id(workspace_id=ws1, idempotency_key="series:ep2:v1")

    assert id1 == id2
    assert id1 != id_other_ws
    assert id1 != id_other_key

    with pytest.raises(ValidationGateError, match="idempotency_key"):
        derive_orchestration_run_id(workspace_id=ws1, idempotency_key="   ")


def test_orchestration_result_is_frozen_and_gemini_free_has_zero_paid_fallbacks() -> None:
    res = EpisodeOrchestrationResult(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        series_id=uuid.uuid4(),
        episode_id=uuid.uuid4(),
        episode_number=1,
        production_run_id=uuid.uuid4(),
        render_job_id=uuid.uuid4(),
        production_package_sha256="a" * 64,
        run_status=ProductionRunStatus.PRODUCING_ASSETS,
        reused_existing_run=False,
        total_cost_usd=Decimal("0.000000"),
    )
    with pytest.raises(ValidationError):
        res.run_status = ProductionRunStatus.APPROVED  # type: ignore[misc]

    registry = ModelProfileRegistry.from_yaml(default_model_profiles_path())
    gemini_free = registry.get("gemini_free")
    assert gemini_free.provider == "gemini"
    assert gemini_free.is_paid_tier is False
    assert gemini_free.fallback_profiles == ()
