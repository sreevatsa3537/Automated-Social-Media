"""Unit tests for StructuredLLMService, repair loop, dev cache, fallbacks, and HTTP adapters."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from media_platform.adapters.llm import (
    DeterministicMockLLMProvider,
    FileLLMCache,
    GeminiLLMProvider,
    OpenAICompatLLMProvider,
    StructuredLLMService,
    extract_json_payload,
)
from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.core.errors import (
    BudgetEnforcementError,
    QuotaExceededError,
    TransientProviderError,
    ValidationGateError,
)
from media_platform.ports.llm import LLMRequest, ModelProfile, ModelProfileRegistry


class _BeatSchema(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    hook: str = Field(min_length=5)
    tension: int = Field(ge=1, le=10)


def _make_registry() -> ModelProfileRegistry:
    return ModelProfileRegistry(
        {
            "primary_free": ModelProfile(
                profile_name="primary_free",
                provider="mock_primary",
                model_name="mock-1",
                is_paid_tier=False,
                fallback_profiles=("fallback_free",),
            ),
            "fallback_free": ModelProfile(
                profile_name="fallback_free",
                provider="mock_fallback",
                model_name="mock-2",
                is_paid_tier=False,
            ),
            "free_to_paid": ModelProfile(
                profile_name="free_to_paid",
                provider="mock_primary",
                model_name="mock-1",
                is_paid_tier=False,
                fallback_profiles=("paid_backup",),
            ),
            "paid_backup": ModelProfile(
                profile_name="paid_backup",
                provider="mock_fallback",
                model_name="paid-2",
                is_paid_tier=True,
                input_cost_per_1m_usd=Decimal("1.00"),
                output_cost_per_1m_usd=Decimal("2.00"),
            ),
        }
    )


def test_extract_json_payload_handles_fences_and_prose() -> None:
    fenced = 'Sure! Here is JSON:\n```json\n{"hook": "Door clicked shut", "tension": 8}\n```'
    assert json.loads(extract_json_payload(fenced)) == {"hook": "Door clicked shut", "tension": 8}

    wrapped = 'Result: {"hook": "Footsteps upstairs", "tension": 9} -- done.'
    assert json.loads(extract_json_payload(wrapped))["tension"] == 9

    with pytest.raises(ValidationGateError):
        extract_json_payload("not json at all")


def test_structured_service_repairs_invalid_output_and_caches_result(tmp_path: Path) -> None:
    provider = DeterministicMockLLMProvider(
        provider_name="mock_primary",
        responses=[
            '{"hook": "ok", "tension": 99}',  # Fails min_length=5 and le=10
            '```json\n{"hook": "The mirror smiled back first.", "tension": 9}\n```',
        ],
    )
    enforcer = InMemoryBudgetPolicyEnforcer(allow_paid_inference=False)
    cache = FileLLMCache(tmp_path / "llm_cache")
    svc = StructuredLLMService(
        providers={"mock_primary": provider},
        registry=_make_registry(),
        budget_enforcer=enforcer,
        cache=cache,
    )

    ws_id = uuid.uuid4()
    res1 = svc.generate_structured(
        workspace_id=ws_id,
        production_run_id=None,
        profile_name="primary_free",
        response_model=_BeatSchema,
        system_prompt="Return strict JSON.",
        user_prompt="Write a thriller hook.",
        max_repair_attempts=2,
        use_cache=True,
    )
    assert res1.cache_hit is False
    assert res1.attempts == 2
    assert res1.repair_attempts == 1
    assert res1.parsed.tension == 9
    assert len(provider.recorded_requests) == 2
    assert "failed strict schema validation" in provider.recorded_requests[1].user_prompt

    # Second identical call hits dev cache with 0 provider calls
    res2 = svc.generate_structured(
        workspace_id=ws_id,
        production_run_id=None,
        profile_name="primary_free",
        response_model=_BeatSchema,
        system_prompt="Return strict JSON.",
        user_prompt="Write a thriller hook.",
        use_cache=True,
    )
    assert res2.cache_hit is True
    assert res2.attempts == 0
    assert res2.parsed == res1.parsed
    assert len(provider.recorded_requests) == 2


def test_fallback_chain_switches_on_429_and_enforces_paid_gate_on_fallback() -> None:
    primary = DeterministicMockLLMProvider(
        provider_name="mock_primary",
        responses=[QuotaExceededError("HTTP 429", context={"latency_ms": 20})],
    )
    fallback = DeterministicMockLLMProvider(
        provider_name="mock_fallback",
        responses=['{"hook": "The key was inside.", "tension": 8}'],
    )
    enforcer = InMemoryBudgetPolicyEnforcer(allow_paid_inference=False)
    svc = StructuredLLMService(
        providers={"mock_primary": primary, "mock_fallback": fallback},
        registry=_make_registry(),
        budget_enforcer=enforcer,
    )

    res = svc.generate_structured(
        workspace_id=uuid.uuid4(),
        production_run_id=None,
        profile_name="primary_free",
        response_model=_BeatSchema,
        system_prompt="Return JSON.",
        user_prompt="Hook please.",
        use_cache=False,
    )
    assert res.profile_name == "fallback_free"
    assert res.parsed.tension == 8

    # Falling back to a PAID profile when ALLOW_PAID_INFERENCE=false MUST fail closed
    primary2 = DeterministicMockLLMProvider(
        provider_name="mock_primary",
        responses=[QuotaExceededError("HTTP 429", context={"latency_ms": 15})],
    )
    fallback2 = DeterministicMockLLMProvider(
        provider_name="mock_fallback",
        responses=['{"hook": "Should never execute", "tension": 5}'],
    )
    svc2 = StructuredLLMService(
        providers={"mock_primary": primary2, "mock_fallback": fallback2},
        registry=_make_registry(),
        budget_enforcer=enforcer,
    )
    with pytest.raises(BudgetEnforcementError, match="ALLOW_PAID_INFERENCE=false"):
        svc2.generate_structured(
            workspace_id=uuid.uuid4(),
            production_run_id=None,
            profile_name="free_to_paid",
            response_model=_BeatSchema,
            system_prompt="Return JSON.",
            user_prompt="Hook please.",
            use_cache=False,
        )
    assert fallback2.recorded_requests == []


def test_gemini_and_openai_compat_adapters_use_headers_and_map_errors_cleanly() -> None:
    gemini_secret = "AIzaSySecretKeyNeverInUrl123456789"
    seen_gemini_urls: list[str] = []
    seen_gemini_headers: list[str] = []

    def _gemini_handler(req: httpx.Request) -> httpx.Response:
        seen_gemini_urls.append(str(req.url))
        seen_gemini_headers.append(req.headers.get("x-goog-api-key", ""))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": '{"hook": "Whisper in attic", "tension": 7}'}]}}
                ],
                "usageMetadata": {"promptTokenCount": 42, "candidatesTokenCount": 18},
            },
        )

    g_provider = GeminiLLMProvider(
        api_key=SecretStr(gemini_secret),
        transport=httpx.MockTransport(_gemini_handler),
    )
    g_profile = ModelProfile(
        profile_name="gemini_free",
        provider="gemini",
        model_name="gemini-2.5-flash",
        is_paid_tier=False,
    )
    g_resp = g_provider.generate(
        LLMRequest(
            profile=g_profile,
            system_prompt="sys",
            user_prompt="usr",
            json_schema=_BeatSchema.model_json_schema(),
        )
    )
    assert gemini_secret not in seen_gemini_urls[0]
    assert seen_gemini_headers[0] == gemini_secret
    assert g_resp.usage.input_tokens == 42
    assert g_resp.usage.output_tokens == 18

    # OpenAI-compatible 429 & timeout handling
    o_profile = ModelProfile(
        profile_name="local_ollama",
        provider="openai_compat",
        model_name="qwen2.5:7b-instruct",
        is_paid_tier=False,
    )
    o_429 = OpenAICompatLLMProvider(
        base_url="http://127.0.0.1:11434/v1",
        transport=httpx.MockTransport(lambda _: httpx.Response(429, text="rate limit")),
    )
    with pytest.raises(QuotaExceededError):
        o_429.generate(LLMRequest(profile=o_profile, system_prompt="s", user_prompt="u"))

    def _raise_timeout(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    o_timeout = OpenAICompatLLMProvider(
        base_url="http://127.0.0.1:11434/v1",
        transport=httpx.MockTransport(_raise_timeout),
    )
    with pytest.raises(TransientProviderError) as exc_info:
        o_timeout.generate(LLMRequest(profile=o_profile, system_prompt="s", user_prompt="u"))
    assert exc_info.value.context.get("timeout") is True
