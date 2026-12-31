"""LLM provider, pricing profile, multimodal request, structured generator & budget ports."""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Literal, Protocol

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from media_platform.core.errors import BudgetEnforcementError

_ONE_MILLION = Decimal("1000000")
_MICRO_USD = Decimal("0.000001")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

LLM_CACHE_KEY_VERSION = "v2"
ALLOWED_LLM_IMAGE_MIME_TYPES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/webp"}
)
LLMImageMimeType = Literal["image/jpeg", "image/png", "image/webp"]
MAX_LLM_IMAGES_PER_REQUEST = 4
MAX_LLM_IMAGE_BYTES = 4 * 1024 * 1024  # 4 MiB per image
MAX_LLM_TOTAL_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB total across request images
ESTIMATED_TOKENS_PER_IMAGE = 258


class LLMMediaInput(BaseModel):
    """Validated immutable raster image payload attached to a multimodal LLMRequest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mime_type: LLMImageMimeType
    data: bytes = Field(repr=False)
    sha256_hash: str = Field(min_length=64, max_length=64)
    byte_size: int = Field(gt=0, le=MAX_LLM_IMAGE_BYTES)

    @classmethod
    def from_bytes(cls, data: bytes, *, mime_type: LLMImageMimeType) -> LLMMediaInput:
        """Construct a verified `LLMMediaInput` from raw raster image bytes."""
        if not data:
            msg = "LLMMediaInput image data must be non-empty."
            raise ValueError(msg)
        return cls(
            mime_type=mime_type,
            data=data,
            sha256_hash=hashlib.sha256(data).hexdigest(),
            byte_size=len(data),
        )

    @model_validator(mode="after")
    def _validate_media_payload(self) -> LLMMediaInput:
        if self.mime_type not in ALLOWED_LLM_IMAGE_MIME_TYPES:
            msg = f"Unsupported LLMMediaInput mime_type: '{self.mime_type}'."
            raise ValueError(msg)
        actual_len = len(self.data)
        if actual_len <= 0:
            msg = "LLMMediaInput image data must be non-empty."
            raise ValueError(msg)
        if actual_len > MAX_LLM_IMAGE_BYTES:
            msg = f"LLMMediaInput image size ({actual_len} bytes) exceeds {MAX_LLM_IMAGE_BYTES}."
            raise ValueError(msg)
        if actual_len != self.byte_size:
            msg = (
                f"LLMMediaInput byte_size ({self.byte_size}) does not match actual data length "
                f"({actual_len})."
            )
            raise ValueError(msg)
        if not _SHA256_HEX_RE.match(self.sha256_hash):
            msg = "LLMMediaInput sha256_hash must be a 64-character lowercase hex digest."
            raise ValueError(msg)
        actual_sha = hashlib.sha256(self.data).hexdigest()
        if actual_sha != self.sha256_hash:
            msg = "LLMMediaInput sha256_hash does not match actual image bytes."
            raise ValueError(msg)
        return self


class ModelProfile(BaseModel):
    """Validated LLM routing profile with explicit pricing and tier classification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_name: str = Field(min_length=1, max_length=64)
    provider: str = Field(min_length=1, max_length=64)
    model_name: str = Field(min_length=1, max_length=128)
    is_paid_tier: bool = False
    input_cost_per_1m_usd: Decimal | None = Field(default=None, ge=Decimal("0"))
    output_cost_per_1m_usd: Decimal | None = Field(default=None, ge=Decimal("0"))
    max_output_tokens: int = Field(default=2048, ge=1, le=65536)
    timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)
    temperature: float = Field(default=0.4, ge=0.0, le=2.0)
    fallback_profiles: tuple[str, ...] = Field(default_factory=tuple)

    @model_validator(mode="after")
    def _validate_free_tier_zero_cost(self) -> ModelProfile:
        has_nonzero_input = (
            self.input_cost_per_1m_usd is not None and self.input_cost_per_1m_usd > Decimal("0")
        )
        has_nonzero_output = (
            self.output_cost_per_1m_usd is not None and self.output_cost_per_1m_usd > Decimal("0")
        )
        if not self.is_paid_tier and (has_nonzero_input or has_nonzero_output):
            msg = (
                f"Free-tier profile '{self.profile_name}' cannot specify non-zero pricing; "
                "set is_paid_tier=True."
            )
            raise ValueError(msg)
        return self

    def estimate_cost_usd(self, *, input_tokens: int, output_tokens: int) -> Decimal:
        """Compute conservative USD cost (ceiling micro-USD); fail closed on unknown pricing."""
        if input_tokens < 0 or output_tokens < 0:
            msg = "Token counts must be non-negative."
            raise ValueError(msg)
        if not self.is_paid_tier:
            return Decimal("0.000000")
        if self.input_cost_per_1m_usd is None or self.output_cost_per_1m_usd is None:
            msg = (
                f"Unknown pricing for paid model profile '{self.profile_name}' "
                f"({self.provider}/{self.model_name})."
            )
            raise BudgetEnforcementError(
                msg,
                context={"profile_name": self.profile_name, "model_name": self.model_name},
            )
        input_cost = (Decimal(input_tokens) * self.input_cost_per_1m_usd) / _ONE_MILLION
        output_cost = (Decimal(output_tokens) * self.output_cost_per_1m_usd) / _ONE_MILLION
        return (input_cost + output_cost).quantize(_MICRO_USD, rounding=ROUND_CEILING)

    def estimate_worst_case_input_tokens(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        image_count: int = 0,
    ) -> int:
        """Conservatively over-estimate input tokens (~3 chars/token + framing + image tokens)."""
        total_chars = len(system_prompt) + len(user_prompt)
        return math.ceil(total_chars / 3) + 256 + (max(0, image_count) * ESTIMATED_TOKENS_PER_IMAGE)


class ModelProfileRegistry:
    """Immutable catalog of validated ModelProfiles loaded from YAML or Python mapping."""

    def __init__(self, profiles: dict[str, ModelProfile]) -> None:
        self._profiles = dict(profiles)

    @classmethod
    def from_yaml(cls, yaml_path: Path) -> ModelProfileRegistry:
        raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), dict):
            msg = f"Invalid model_profiles YAML structure in {yaml_path}"
            raise ValueError(msg)

        parsed: dict[str, ModelProfile] = {}
        for name, cfg in raw["profiles"].items():
            if not isinstance(cfg, dict):
                msg = f"Profile '{name}' must be a mapping."
                raise ValueError(msg)
            parsed[str(name)] = ModelProfile(profile_name=str(name), **cfg)
        return cls(parsed)

    def get(self, profile_name: str) -> ModelProfile:
        profile = self._profiles.get(profile_name)
        if profile is None:
            msg = f"Unknown model profile '{profile_name}' (fail-closed)."
            raise BudgetEnforcementError(msg, context={"profile_name": profile_name})
        return profile

    def resolve_chain(self, profile_name: str) -> list[ModelProfile]:
        """Return ordered primary + fallback profiles without cycles."""
        chain: list[ModelProfile] = []
        visited: set[str] = set()
        queue = [profile_name]
        while queue:
            current = queue.pop(0)
            if current in visited:
                continue
            visited.add(current)
            profile = self.get(current)
            chain.append(profile)
            for fb in profile.fallback_profiles:
                if fb not in visited:
                    queue.append(fb)
        return chain

    def list_names(self) -> list[str]:
        return sorted(self._profiles.keys())


class LLMRequest(BaseModel):
    """Provider-agnostic text/JSON/multimodal generation request."""

    model_config = ConfigDict(frozen=True)

    profile: ModelProfile
    system_prompt: str
    user_prompt: str
    json_schema: dict[str, Any] | None = None
    media_inputs: tuple[LLMMediaInput, ...] = Field(
        default_factory=tuple,
        max_length=MAX_LLM_IMAGES_PER_REQUEST,
    )
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_output_tokens: int | None = Field(default=None, ge=1, le=65536)

    @model_validator(mode="after")
    def _validate_total_media_bytes(self) -> LLMRequest:
        total_bytes = sum(m.byte_size for m in self.media_inputs)
        if total_bytes > MAX_LLM_TOTAL_IMAGE_BYTES:
            msg = (
                f"Total attached image bytes ({total_bytes}) exceeds limit "
                f"({MAX_LLM_TOTAL_IMAGE_BYTES})."
            )
            raise ValueError(msg)
        return self

    @property
    def effective_temperature(self) -> float:
        return self.profile.temperature if self.temperature is None else self.temperature

    @property
    def effective_max_output_tokens(self) -> int:
        return (
            self.profile.max_output_tokens
            if self.max_output_tokens is None
            else self.max_output_tokens
        )

    def prompt_hash(self) -> str:
        payload: dict[str, Any] = {
            "cache_version": LLM_CACHE_KEY_VERSION,
            "profile_name": self.profile.profile_name,
            "provider": self.profile.provider,
            "model_name": self.profile.model_name,
            "system_prompt": self.system_prompt,
            "user_prompt": self.user_prompt,
            "json_schema": self.json_schema,
            "temperature": self.effective_temperature,
            "max_output_tokens": self.effective_max_output_tokens,
        }
        if self.media_inputs:
            payload["media_inputs"] = [
                {
                    "mime_type": m.mime_type,
                    "sha256_hash": m.sha256_hash,
                    "byte_size": m.byte_size,
                }
                for m in self.media_inputs
            ]
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()


class LLMUsage(BaseModel):
    """Measured token usage and latency returned by a provider call."""

    model_config = ConfigDict(frozen=True)

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    latency_ms: int = Field(default=0, ge=0)


class LLMResponse(BaseModel):
    """Raw textual response and usage metadata from a provider adapter."""

    model_config = ConfigDict(frozen=True)

    raw_text: str
    provider: str
    model_name: str
    usage: LLMUsage


class BudgetReservation(BaseModel):
    """Pre-socket budget hold recorded before an external provider request executes."""

    model_config = ConfigDict(frozen=True)

    reservation_id: uuid.UUID
    workspace_id: uuid.UUID
    production_run_id: uuid.UUID | None
    provider: str
    model_name: str
    is_paid_tier: bool
    prompt_hash: str = Field(min_length=64, max_length=64)
    reserved_cost_usd: Decimal = Field(ge=Decimal("0"))


@dataclass(frozen=True)
class StructuredGenerationResult[ModelT: BaseModel]:
    """Validated Pydantic model output with full accounting and repair telemetry."""

    parsed: ModelT
    profile_name: str
    provider: str
    model_name: str
    cache_hit: bool
    attempts: int
    repair_attempts: int
    total_input_tokens: int
    total_output_tokens: int
    total_latency_ms: int
    total_cost_usd: Decimal


class LLMProviderPort(Protocol):
    """Vendor-agnostic LLM completion interface implemented by concrete adapters."""

    @property
    def provider_name(self) -> str: ...

    def generate(self, request: LLMRequest) -> LLMResponse:
        """Execute a single completion request with strict timeouts and typed errors."""
        ...


class StructuredLLMGeneratorPort(Protocol):
    """High-level budget-gated structured generation contract for Content & Production planes."""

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
        """Generate and validate a Pydantic model under budget guardrails."""
        ...


class BudgetEnforcerPort(Protocol):
    """Two-phase pre-socket budget reservation and settlement contract."""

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
        """Atomically verify policy/caps and reserve worst-case cost before opening a socket."""
        ...

    def settle_success(
        self,
        reservation: BudgetReservation,
        *,
        usage: LLMUsage,
        profile: ModelProfile,
    ) -> Decimal:
        """Settle reservation with actual billed cost and update usage telemetry."""
        ...

    def settle_zero_cost_failure(
        self,
        reservation: BudgetReservation,
        *,
        latency_ms: int = 0,
    ) -> None:
        """Release reserved budget when a request failed cleanly without incurring charges."""
        ...

    def settle_timeout_unreconciled(
        self,
        reservation: BudgetReservation,
        *,
        latency_ms: int = 0,
    ) -> Decimal:
        """Lock worst-case reserved cost when a provider timeout makes billing uncertain."""
        ...
