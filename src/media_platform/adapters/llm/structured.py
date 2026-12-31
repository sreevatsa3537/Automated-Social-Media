"""Budget-gated structured LLM generation with multimodal inputs, repair loop, and dev cache."""

from __future__ import annotations

import contextlib
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from pydantic import BaseModel, ValidationError

from media_platform.adapters.llm.cache import FileLLMCache
from media_platform.core.errors import (
    BudgetEnforcementError,
    QuotaExceededError,
    TransientProviderError,
    ValidationGateError,
)
from media_platform.ports.llm import (
    BudgetEnforcerPort,
    LLMMediaInput,
    LLMProviderPort,
    LLMRequest,
    ModelProfile,
    ModelProfileRegistry,
    StructuredGenerationResult,
)

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_ZERO_USD = Decimal("0.000000")


def extract_json_payload(raw_text: str) -> str:
    """Extract the first valid JSON object/array from raw model output or markdown fences."""
    cleaned = raw_text.strip()
    if not cleaned:
        msg = "Model returned empty response."
        raise ValidationGateError(msg)

    fenced = _FENCE_RE.search(cleaned)
    if fenced:
        cleaned = fenced.group(1).strip()

    with contextlib.suppress(json.JSONDecodeError):
        parsed = json.loads(cleaned)
        if isinstance(parsed, (dict, list)):
            return cleaned

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch not in "{[":
            continue
        try:
            obj, end_idx = decoder.raw_decode(cleaned, idx)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, (dict, list)):
            return cleaned[idx:end_idx]

    msg = "Model output did not contain a valid JSON payload."
    raise ValidationGateError(msg)


def _build_repair_prompt(
    *,
    original_user_prompt: str,
    bad_output: str,
    error_detail: str,
    schema_json: str,
) -> str:
    return (
        "Your previous JSON output failed strict schema validation.\n"
        f"Validation error:\n{error_detail[:1500]}\n\n"
        f"Previous invalid output:\n{bad_output[:2000]}\n\n"
        f"Required JSON Schema:\n{schema_json}\n\n"
        f"Original task:\n{original_user_prompt}\n\n"
        "Return ONLY valid JSON matching the schema with zero prose or markdown fences."
    )


@dataclass
class _AttemptAccumulator:
    """Tracks cumulative attempts, tokens, latency, and billed cost across retries & fallbacks."""

    attempts: int = 0
    repair_attempts: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_latency_ms: int = 0
    total_cost_usd: Decimal = _ZERO_USD


class StructuredLLMService:
    """Orchestrates dev cache, pre-socket budget reservations, fallbacks, and schema repair."""

    def __init__(
        self,
        *,
        providers: Mapping[str, LLMProviderPort],
        registry: ModelProfileRegistry,
        budget_enforcer: BudgetEnforcerPort,
        cache: FileLLMCache | None = None,
    ) -> None:
        self._providers = dict(providers)
        self._registry = registry
        self._budget = budget_enforcer
        self._cache = cache

    @property
    def registry(self) -> ModelProfileRegistry:
        """Return the immutable ModelProfileRegistry backing this service."""
        return self._registry

    def _run_profile_with_repair[ModelT: BaseModel](
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        profile: ModelProfile,
        provider: LLMProviderPort,
        response_model: type[ModelT],
        system_prompt: str,
        user_prompt: str,
        schema: dict[str, object],
        schema_json: str,
        max_repair_attempts: int,
        temperature: float | None,
        max_output_tokens: int | None,
        media_inputs: tuple[LLMMediaInput, ...],
        acc: _AttemptAccumulator,
    ) -> ModelT:
        current_prompt = user_prompt
        last_error_msg = ""

        for attempt_idx in range(max_repair_attempts + 1):
            req = LLMRequest(
                profile=profile,
                system_prompt=system_prompt,
                user_prompt=current_prompt,
                json_schema=schema,
                media_inputs=media_inputs,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
            )
            est_in = profile.estimate_worst_case_input_tokens(
                system_prompt,
                current_prompt,
                image_count=len(media_inputs),
            )
            reservation = self._budget.reserve(
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                profile=profile,
                prompt_hash=req.prompt_hash(),
                estimated_input_tokens=est_in,
                max_output_tokens=req.effective_max_output_tokens,
            )
            acc.attempts += 1

            try:
                resp = provider.generate(req)
            except TransientProviderError as exc:
                latency = int(exc.context.get("latency_ms", 0))
                acc.total_latency_ms += max(0, latency)
                if exc.context.get("timeout") is True:
                    acc.total_cost_usd += self._budget.settle_timeout_unreconciled(
                        reservation, latency_ms=latency
                    )
                else:
                    self._budget.settle_zero_cost_failure(reservation, latency_ms=latency)
                raise
            except QuotaExceededError as exc:
                latency = int(exc.context.get("latency_ms", 0))
                acc.total_latency_ms += max(0, latency)
                self._budget.settle_zero_cost_failure(reservation, latency_ms=latency)
                raise
            except Exception:
                self._budget.settle_zero_cost_failure(reservation, latency_ms=0)
                raise

            call_cost = self._budget.settle_success(
                reservation, usage=resp.usage, profile=profile
            )
            acc.total_input_tokens += resp.usage.input_tokens
            acc.total_output_tokens += resp.usage.output_tokens
            acc.total_latency_ms += resp.usage.latency_ms
            acc.total_cost_usd += call_cost

            try:
                extracted = extract_json_payload(resp.raw_text)
                parsed = response_model.model_validate_json(extracted)
            except (ValidationGateError, ValidationError, ValueError) as exc:
                last_error_msg = str(exc)
                if attempt_idx >= max_repair_attempts:
                    msg = (
                        f"Structured output failed validation after {attempt_idx + 1} attempt(s) "
                        f"on profile '{profile.profile_name}': {last_error_msg}"
                    )
                    raise ValidationGateError(
                        msg,
                        context={
                            "profile_name": profile.profile_name,
                            "attempts": attempt_idx + 1,
                        },
                    ) from exc
                acc.repair_attempts += 1
                current_prompt = _build_repair_prompt(
                    original_user_prompt=user_prompt,
                    bad_output=resp.raw_text,
                    error_detail=last_error_msg,
                    schema_json=schema_json,
                )
            else:
                return parsed

        msg = f"Structured generation exhausted without result: {last_error_msg}"
        raise ValidationGateError(msg)

    def generate_structured[ModelT: BaseModel](
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        profile_name: str,
        response_model: type[ModelT],
        system_prompt: str,
        user_prompt: str,
        max_repair_attempts: int = 2,
        use_cache: bool = True,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        media_inputs: Sequence[LLMMediaInput] = (),
    ) -> StructuredGenerationResult[ModelT]:
        """Generate a strictly validated Pydantic object with caching, budgets, and fallbacks."""
        if max_repair_attempts < 0:
            msg = "max_repair_attempts must be >= 0."
            raise ValueError(msg)

        media_tuple = tuple(media_inputs)
        chain = self._registry.resolve_chain(profile_name)
        schema = response_model.model_json_schema()
        schema_json = json.dumps(
            schema, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        primary_profile = chain[0]
        primary_req = LLMRequest(
            profile=primary_profile,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            json_schema=schema,
            media_inputs=media_tuple,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
        primary_cache_key = primary_req.prompt_hash()

        if use_cache and self._cache is not None:
            cached = self._cache.get(primary_cache_key)
            if (
                cached is not None
                and cached.get("profile_name") == primary_profile.profile_name
                and "parsed" in cached
            ):
                parsed_cached: ModelT | None = None
                with contextlib.suppress(ValidationError):
                    parsed_cached = response_model.model_validate(cached["parsed"])
                if parsed_cached is not None:
                    return StructuredGenerationResult(
                        parsed=parsed_cached,
                        profile_name=primary_profile.profile_name,
                        provider=str(cached.get("provider", primary_profile.provider)),
                        model_name=str(cached.get("model_name", primary_profile.model_name)),
                        cache_hit=True,
                        attempts=0,
                        repair_attempts=0,
                        total_input_tokens=0,
                        total_output_tokens=0,
                        total_latency_ms=0,
                        total_cost_usd=_ZERO_USD,
                    )

        acc = _AttemptAccumulator()
        last_err: Exception | None = None
        for profile in chain:
            provider = self._providers.get(profile.provider)
            if provider is None:
                last_err = ValidationGateError(
                    f"No provider adapter registered for '{profile.provider}'."
                )
                continue

            try:
                parsed = self._run_profile_with_repair(
                    workspace_id=workspace_id,
                    production_run_id=production_run_id,
                    profile=profile,
                    provider=provider,
                    response_model=response_model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    schema=schema,
                    schema_json=schema_json,
                    max_repair_attempts=max_repair_attempts,
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                    media_inputs=media_tuple,
                    acc=acc,
                )
            except (
                TransientProviderError,
                QuotaExceededError,
                BudgetEnforcementError,
                ValidationGateError,
            ) as exc:
                last_err = exc
                continue
            else:
                # Never poison primary_profile's cache entry with a fallback profile's output.
                if (
                    use_cache
                    and self._cache is not None
                    and profile.profile_name == primary_profile.profile_name
                ):
                    self._cache.put(
                        primary_cache_key,
                        {
                            "profile_name": profile.profile_name,
                            "provider": profile.provider,
                            "model_name": profile.model_name,
                            "parsed": parsed.model_dump(mode="json"),
                        },
                    )
                return StructuredGenerationResult(
                    parsed=parsed,
                    profile_name=profile.profile_name,
                    provider=profile.provider,
                    model_name=profile.model_name,
                    cache_hit=False,
                    attempts=acc.attempts,
                    repair_attempts=acc.repair_attempts,
                    total_input_tokens=acc.total_input_tokens,
                    total_output_tokens=acc.total_output_tokens,
                    total_latency_ms=acc.total_latency_ms,
                    total_cost_usd=acc.total_cost_usd,
                )

        if last_err is not None:
            raise last_err
        msg = f"Unable to resolve any usable provider for profile '{profile_name}'."
        raise ValidationGateError(msg)
