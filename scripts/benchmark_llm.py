"""Zero-cost-by-default Phase 2 LLM structured-output & cache benchmark CLI.

Usage:
    uv run --active python scripts/benchmark_llm.py --profile mock_dev --runs 3
"""

from __future__ import annotations

import argparse
import json
import uuid
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from media_platform.adapters.llm import (
    DeterministicMockLLMProvider,
    FileLLMCache,
    StructuredLLMService,
)
from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.ports.llm import LLMRequest, ModelProfileRegistry


class ThrillerHookSample(BaseModel):
    """Sample strict structured schema used to verify Phase 2 extraction, repair, and caching."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    hook_line: str = Field(min_length=10, max_length=160)
    twist_clue: str = Field(min_length=10, max_length=200)
    suspense_score: int = Field(ge=1, le=10)


def _mock_responder(request: LLMRequest) -> str:
    _ = request
    return json.dumps(
        {
            "hook_line": "The elevator stopped between floors, and the camera feed showed me alone.",
            "twist_clue": "My own reflection blinked half a second late.",
            "suspense_score": 9,
        }
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 2 structured LLM benchmark CLI.")
    parser.add_argument("--profile", default="mock_dev", help="Profile from config/model_profiles.yaml")
    parser.add_argument("--runs", type=int, default=3, help="Number of benchmark iterations")
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable FileLLMCache to benchmark uncached provider calls.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    repo_root = Path(__file__).resolve().parents[1]
    registry = ModelProfileRegistry.from_yaml(repo_root / "config" / "model_profiles.yaml")
    cache = None if args.no_cache else FileLLMCache(repo_root / ".cache" / "llm_benchmark_cache")

    enforcer = InMemoryBudgetPolicyEnforcer(
        allow_paid_inference=False,
        daily_budget_usd=Decimal("0.00"),
        per_job_max_cost_usd=Decimal("0.00"),
    )
    service = StructuredLLMService(
        providers={"mock": DeterministicMockLLMProvider(responder=_mock_responder)},
        registry=registry,
        budget_enforcer=enforcer,
        cache=cache,
    )

    ws_id = uuid.uuid4()
    print(f"\n=== Phase 2 LLM Benchmark (profile={args.profile}, runs={args.runs}) ===\n")
    for idx in range(1, args.runs + 1):
        res = service.generate_structured(
            workspace_id=ws_id,
            production_run_id=None,
            profile_name=args.profile,
            response_model=ThrillerHookSample,
            system_prompt="You are a concise psychological thriller writer. Return strict JSON.",
            user_prompt="Write a 1-sentence 3-second vertical Short hook and a subtle twist clue.",
            use_cache=not args.no_cache,
        )
        print(
            f"Run {idx}: cache_hit={res.cache_hit} | attempts={res.attempts} | "
            f"repairs={res.repair_attempts} | tokens=({res.total_input_tokens}/{res.total_output_tokens}) | "
            f"latency={res.total_latency_ms}ms | cost=${res.total_cost_usd}"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
