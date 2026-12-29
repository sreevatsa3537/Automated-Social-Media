"""Control Plane Admin Provider Governance & Allowlist Policy Service.

Allows the Admin to govern which visual, TTS, alignment, and LLM providers are allowed per
channel (persisted in `channels.config_json["provider_policy"]` with zero DB migrations)
and which visual production mode is active:
  - `LOCAL_AI_KEYFRAME` ($0.00 local `sd_cpp` AI keyframes + FFmpeg 2.5D motion)
  - `HYBRID_KEYFRAME_I2V` (local AI keyframes for all scenes; cloud/GPU I2V on hero scenes)
  - `FULL_AI_VIDEO` (full AI video on every scene via `muapi`, `open_gen_ai`, `wan2gp`, `veo`, `fal`)
  - `STOCK_OR_LOCAL_VIDEO` (retained Option 2: `pexels` or `local_footage`)

Security invariants:
- `synthetic` can NEVER be added to any production allowlist (fail-closed `SecurityViolationError`).
- Every Admin policy update locks the `Channel` row `FOR UPDATE` and writes an immutable
  `PROVIDER_POLICY_UPDATED` `AuditEvent`.
- When `authorized_admins` is configured, non-admin actors are rejected fail-closed.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Collection
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.core import AuditEvent, Channel
from media_platform.db.session import session_scope

logger = get_logger(__name__)

POLICY_CONFIG_KEY = "provider_policy"

VisualMode = Literal[
    "LOCAL_AI_KEYFRAME",
    "HYBRID_KEYFRAME_I2V",
    "FULL_AI_VIDEO",
    "STOCK_OR_LOCAL_VIDEO",
]

AllowedVisualProvider = Literal[
    "sd_cpp",
    "muapi",
    "open_gen_ai",
    "wan2gp",
    "hybrid",
    "veo",
    "fal",
    "pexels",
    "local_footage",
]

AllowedTTSProvider = Literal[
    "voicestudio",
    "kokoro",
    "piper",
]

AllowedAlignerProvider = Literal[
    "whisper",
    "proportional",
]

AllowedLLMProvider = Literal[
    "openai_compat",
    "gemini",
]

PAID_VISUAL_PROVIDERS: frozenset[str] = frozenset({"muapi", "open_gen_ai", "veo", "fal"})
ALL_PRODUCTION_VISUAL_PROVIDERS: frozenset[str] = frozenset(
    {"sd_cpp", "muapi", "open_gen_ai", "wan2gp", "hybrid", "veo", "fal", "pexels", "local_footage"}
)
ALL_PRODUCTION_TTS_PROVIDERS: frozenset[str] = frozenset({"voicestudio", "kokoro", "piper"})
ALL_PRODUCTION_ALIGNERS: frozenset[str] = frozenset({"whisper", "proportional"})
ALL_PRODUCTION_LLM_PROVIDERS: frozenset[str] = frozenset({"openai_compat", "gemini"})

_FORBIDDEN_SYNTHETIC_NAMES: frozenset[str] = frozenset(
    {"synthetic", "local_synthetic_visual", "local_synthetic_tts", "mock"}
)


class ProviderPolicy(BaseModel):
    """Admin-governed provider allowlist and visual generation mode for a channel."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    visual_mode: VisualMode = "LOCAL_AI_KEYFRAME"
    allowed_visual_providers: tuple[AllowedVisualProvider, ...] = (
        "sd_cpp",
        "muapi",
        "open_gen_ai",
        "wan2gp",
        "hybrid",
        "veo",
        "fal",
        "pexels",
        "local_footage",
    )
    primary_keyframe_provider: AllowedVisualProvider = "sd_cpp"
    primary_video_provider: AllowedVisualProvider = "muapi"
    allowed_fallback_order: tuple[AllowedVisualProvider, ...] = ()
    hero_scene_indices: tuple[int, ...] = (0, -1)

    allowed_tts_providers: tuple[AllowedTTSProvider, ...] = ("voicestudio", "kokoro", "piper")
    primary_tts_provider: AllowedTTSProvider = "voicestudio"

    allowed_aligners: tuple[AllowedAlignerProvider, ...] = ("whisper", "proportional")
    primary_aligner: AllowedAlignerProvider = "whisper"

    allowed_llm_providers: tuple[AllowedLLMProvider, ...] = ("openai_compat", "gemini")
    primary_llm_profile: str = Field(default="freellmapi_free", min_length=1, max_length=64)

    allow_paid_visuals: bool = False

    @field_validator(
        "allowed_visual_providers",
        "allowed_fallback_order",
        "allowed_tts_providers",
        "allowed_aligners",
        "allowed_llm_providers",
        mode="before",
    )
    @classmethod
    def _reject_synthetic_and_dedup(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple, set, frozenset)):
            cleaned: list[str] = []
            for item in value:
                norm = str(item).strip().lower()
                if norm in _FORBIDDEN_SYNTHETIC_NAMES:
                    msg = (
                        f"Forbidden placeholder/mock provider '{norm}' cannot be added to a "
                        "production Admin ProviderPolicy allowlist."
                    )
                    raise SecurityViolationError(msg, context={"provider": norm})
                if norm and norm not in cleaned:
                    cleaned.append(norm)
            return tuple(cleaned)
        return value

    @model_validator(mode="after")
    def _validate_consistency(self) -> ProviderPolicy:
        if not self.allowed_visual_providers:
            msg = "allowed_visual_providers must contain at least one real visual provider."
            raise ValueError(msg)
        if not self.allowed_tts_providers:
            msg = "allowed_tts_providers must contain at least one real TTS provider."
            raise ValueError(msg)
        if not self.allowed_aligners:
            msg = "allowed_aligners must contain at least one alignment provider."
            raise ValueError(msg)
        if not self.allowed_llm_providers:
            msg = "allowed_llm_providers must contain at least one LLM provider."
            raise ValueError(msg)

        allowed_vis = set(self.allowed_visual_providers)
        if self.visual_mode in {"LOCAL_AI_KEYFRAME", "HYBRID_KEYFRAME_I2V"} and (
            self.primary_keyframe_provider not in allowed_vis
        ):
            msg = (
                f"primary_keyframe_provider '{self.primary_keyframe_provider}' must be in "
                f"allowed_visual_providers={list(self.allowed_visual_providers)}."
            )
            raise ValueError(msg)

        if self.visual_mode in {"HYBRID_KEYFRAME_I2V", "FULL_AI_VIDEO", "STOCK_OR_LOCAL_VIDEO"}:
            if self.primary_video_provider not in allowed_vis:
                msg = (
                    f"primary_video_provider '{self.primary_video_provider}' must be in "
                    f"allowed_visual_providers={list(self.allowed_visual_providers)}."
                )
                raise ValueError(msg)

        for fb in self.allowed_fallback_order:
            if fb not in allowed_vis:
                msg = (
                    f"Fallback provider '{fb}' must be in allowed_visual_providers="
                    f"{list(self.allowed_visual_providers)}."
                )
                raise ValueError(msg)

        if self.primary_tts_provider not in set(self.allowed_tts_providers):
            msg = (
                f"primary_tts_provider '{self.primary_tts_provider}' must be in "
                f"allowed_tts_providers={list(self.allowed_tts_providers)}."
            )
            raise ValueError(msg)

        if self.primary_aligner not in set(self.allowed_aligners):
            msg = (
                f"primary_aligner '{self.primary_aligner}' must be in "
                f"allowed_aligners={list(self.allowed_aligners)}."
            )
            raise ValueError(msg)

        return self

    def effective_visual_provider(self) -> AllowedVisualProvider:
        """Return the primary visual adapter name to instantiate for this policy."""
        if self.visual_mode == "LOCAL_AI_KEYFRAME":
            return self.primary_keyframe_provider
        if self.visual_mode == "HYBRID_KEYFRAME_I2V":
            return "hybrid"
        return self.primary_video_provider

    def requires_video_footage(self) -> bool:
        """Return True if EVERY scene must be a moving video clip (not a static AI keyframe)."""
        return self.visual_mode in {"FULL_AI_VIDEO", "STOCK_OR_LOCAL_VIDEO"}

    def resolved_hero_scenes(self, scene_count: int) -> set[int]:
        """Resolve hero scene indices (supporting negative indices like -1) for HYBRID mode."""
        if scene_count <= 0:
            return set()
        if self.visual_mode == "LOCAL_AI_KEYFRAME":
            return set()
        if self.visual_mode in {"FULL_AI_VIDEO", "STOCK_OR_LOCAL_VIDEO"}:
            return set(range(scene_count))
        resolved: set[int] = set()
        for raw_idx in self.hero_scene_indices:
            idx = scene_count + raw_idx if raw_idx < 0 else raw_idx
            if 0 <= idx < scene_count:
                resolved.add(idx)
        return resolved

    def canonical_sha256(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
        return hashlib.sha256(raw).hexdigest()


DEFAULT_PROVIDER_POLICY = ProviderPolicy()


def enforce_provider_allowed(
    policy: ProviderPolicy,
    *,
    capability: Literal["visual", "tts", "aligner", "llm"],
    provider: str,
    allow_paid_inference: bool = False,
) -> None:
    """Fail closed if `provider` is synthetic, not on Admin allowlist, or blocked by paid gate."""
    norm = provider.strip().lower()
    if norm in _FORBIDDEN_SYNTHETIC_NAMES:
        msg = f"Provider '{provider}' is a synthetic/mock stub forbidden by Admin ProviderPolicy."
        raise SecurityViolationError(msg, context={"capability": capability, "provider": norm})

    if capability == "visual":
        if norm not in set(policy.allowed_visual_providers):
            msg = (
                f"Visual provider '{norm}' is blocked by Admin ProviderPolicy allowlist "
                f"({list(policy.allowed_visual_providers)})."
            )
            raise SecurityViolationError(msg, context={"capability": capability, "provider": norm})
        if norm in PAID_VISUAL_PROVIDERS and not (policy.allow_paid_visuals and allow_paid_inference):
            msg = (
                f"Paid visual provider '{norm}' blocked: requires BOTH Admin policy "
                "allow_paid_visuals=true AND global ALLOW_PAID_INFERENCE=true."
            )
            raise SecurityViolationError(msg, context={"capability": capability, "provider": norm})
    elif capability == "tts":
        if norm not in set(policy.allowed_tts_providers):
            msg = (
                f"TTS provider '{norm}' is blocked by Admin ProviderPolicy allowlist "
                f"({list(policy.allowed_tts_providers)})."
            )
            raise SecurityViolationError(msg, context={"capability": capability, "provider": norm})
    elif capability == "aligner":
        if norm not in set(policy.allowed_aligners):
            msg = (
                f"Aligner '{norm}' is blocked by Admin ProviderPolicy allowlist "
                f"({list(policy.allowed_aligners)})."
            )
            raise SecurityViolationError(msg, context={"capability": capability, "provider": norm})
    elif capability == "llm":
        if norm not in set(policy.allowed_llm_providers):
            msg = (
                f"LLM provider '{norm}' is blocked by Admin ProviderPolicy allowlist "
                f"({list(policy.allowed_llm_providers)})."
            )
            raise SecurityViolationError(msg, context={"capability": capability, "provider": norm})


class ProviderPolicyService:
    """Control Plane service managing Admin-controlled per-channel ProviderPolicy records."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        authorized_admins: Collection[str] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._authorized_admins = (
            frozenset(a.strip() for a in authorized_admins if a.strip())
            if authorized_admins is not None
            else None
        )

    def _validate_admin(self, actor: str) -> str:
        cleaned = actor.strip()
        if not cleaned or len(cleaned) > 128:
            msg = "Admin actor must be 1..128 non-whitespace characters."
            raise ValidationGateError(msg)
        if self._authorized_admins is not None and cleaned not in self._authorized_admins:
            msg = f"Actor '{cleaned}' is not authorized to modify Admin ProviderPolicy."
            raise SecurityViolationError(msg, context={"actor": cleaned})
        return cleaned

    def get_channel_policy_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
    ) -> ProviderPolicy:
        """Load the effective Admin ProviderPolicy for a channel (or DEFAULT_PROVIDER_POLICY)."""
        channel = session.scalar(
            select(Channel).where(
                Channel.workspace_id == workspace_id,
                Channel.id == channel_id,
            )
        )
        if channel is None:
            msg = f"Channel {channel_id} not found in workspace {workspace_id}."
            raise LookupError(msg)

        cfg = channel.config_json if isinstance(channel.config_json, dict) else {}
        raw_policy = cfg.get(POLICY_CONFIG_KEY)
        if raw_policy is None:
            return DEFAULT_PROVIDER_POLICY
        return ProviderPolicy.model_validate(raw_policy)

    def get_channel_policy(
        self,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
    ) -> ProviderPolicy:
        with session_scope(self._session_factory) as session:
            return self.get_channel_policy_in_session(
                session,
                workspace_id=workspace_id,
                channel_id=channel_id,
            )

    def set_channel_policy_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
        policy: ProviderPolicy,
        actor: str,
        reason: str = "",
    ) -> ProviderPolicy:
        """Atomically update a channel's Admin ProviderPolicy and write a durable AuditEvent."""
        clean_actor = self._validate_admin(actor)
        channel = session.scalar(
            select(Channel)
            .where(
                Channel.workspace_id == workspace_id,
                Channel.id == channel_id,
            )
            .with_for_update()
        )
        if channel is None:
            msg = f"Channel {channel_id} not found in workspace {workspace_id}."
            raise LookupError(msg)

        existing_cfg = dict(channel.config_json) if isinstance(channel.config_json, dict) else {}
        prev_raw = existing_cfg.get(POLICY_CONFIG_KEY)
        prev_sha = (
            ProviderPolicy.model_validate(prev_raw).canonical_sha256()
            if isinstance(prev_raw, dict)
            else None
        )

        new_sha = policy.canonical_sha256()
        existing_cfg[POLICY_CONFIG_KEY] = policy.model_dump(mode="json")
        channel.config_json = existing_cfg
        session.flush()

        session.add(
            AuditEvent(
                workspace_id=workspace_id,
                actor=clean_actor,
                event_type="PROVIDER_POLICY_UPDATED",
                resource_type="channel",
                resource_id=str(channel_id),
                details_json={
                    "previous_policy_sha256": prev_sha,
                    "new_policy_sha256": new_sha,
                    "visual_mode": policy.visual_mode,
                    "allowed_visual_providers": list(policy.allowed_visual_providers),
                    "primary_keyframe_provider": policy.primary_keyframe_provider,
                    "primary_video_provider": policy.primary_video_provider,
                    "allowed_tts_providers": list(policy.allowed_tts_providers),
                    "primary_tts_provider": policy.primary_tts_provider,
                    "allow_paid_visuals": policy.allow_paid_visuals,
                    "reason": reason.strip()[:500],
                },
            )
        )
        session.flush()

        with bind_log_context(workspace_id=workspace_id):
            logger.info(
                "provider_policy_updated",
                channel_id=str(channel_id),
                actor=clean_actor,
                visual_mode=policy.visual_mode,
                policy_sha256=new_sha,
            )
        return policy

    def set_channel_policy(
        self,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
        policy: ProviderPolicy,
        actor: str,
        reason: str = "",
    ) -> ProviderPolicy:
        with session_scope(self._session_factory) as session:
            return self.set_channel_policy_in_session(
                session,
                workspace_id=workspace_id,
                channel_id=channel_id,
                policy=policy,
                actor=actor,
                reason=reason,
            )
