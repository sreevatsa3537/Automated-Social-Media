"""Engine-agnostic, versioned ProductionPackage contracts (v1 & v2).

Emitted by Content Plane engines (FictionEngine, TrendEngine) and consumed by Production Plane.
Must NEVER import from production/, adapters/, or db/.

Versioning guarantee:
- `ProductionPackageV1` (`schema_version="1.0"`) is strictly preserved without extra serialized
  default fields so already-persisted V1 packages retain identical `canonical_sha256()` digests.
- `ProductionPackageV2` (`schema_version="2.0"`) adds persistent narrator identity locking,
  optional character voice mappings, optional series/scene visual continuity bible, optional
  validated `shot_plan_batch`, prop state tracking, and explicit duration bounds capped at
  `MAX_FILM_DURATION_SEC` (300s).
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from media_platform.contracts.shot_plan import ShotPlanBatch
from media_platform.contracts.visual_types import (
    EnvironmentType as EnvironmentType,
)
from media_platform.contracts.visual_types import (
    TimeOfDay as TimeOfDay,
)
from media_platform.core.constants import MAX_FILM_DURATION_SEC


class SceneDirective(BaseModel):
    """Single visual/narration beat inside a ProductionPackageV1."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    narration_text: str = Field(min_length=1, max_length=1200)
    visual_prompt: str = Field(min_length=1, max_length=1200)
    camera_motion: Literal["static", "zoom_in", "zoom_out", "pan_left", "pan_right"] = "zoom_in"
    transition_in: Literal["cut", "fade", "dissolve"] = "fade"
    min_duration_sec: float = Field(default=2.0, gt=0.0, le=30.0)


class AudioMixDirective(BaseModel):
    """Deterministic voice/BGM mixing parameters."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    voice_id: str = Field(min_length=1, max_length=64)
    bgm_mood: str = Field(default="dark_tension", min_length=1, max_length=64)
    target_lufs: float = Field(default=-14.0, ge=-24.0, le=-10.0)
    subtitle_margin_v: int = Field(default=440, ge=420, le=900)


class PublishMetadata(BaseModel):
    """Platform-ready metadata locked into the human approval bundle (Unicode NFC normalized)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str = Field(min_length=3, max_length=100)
    description: str = Field(default="", max_length=5000)
    tags: tuple[str, ...] = Field(default_factory=tuple, max_length=25)
    contains_synthetic_media: bool = Field(default=True)

    @field_validator("title", "description", mode="before")
    @classmethod
    def _normalize_text(cls, value: str) -> str:
        return unicodedata.normalize("NFC", value) if isinstance(value, str) else value

    @field_validator("tags", mode="before")
    @classmethod
    def _normalize_tags(cls, value: tuple[str, ...] | list[str]) -> tuple[str, ...]:
        return tuple(unicodedata.normalize("NFC", str(tag)) for tag in value)


class ProductionPackageV1(BaseModel):
    """Canonical legacy v1 contract handoff from Content Plane to Production Plane."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    workspace_id: uuid.UUID
    channel_id: uuid.UUID
    engine_type: Literal["FICTION", "TREND"]
    source_reference_id: str = Field(min_length=1, max_length=128)
    hook_text: str = Field(min_length=1, max_length=300)
    scenes: tuple[SceneDirective, ...] = Field(min_length=1, max_length=20)
    audio_mix: AudioMixDirective
    publish_metadata: PublishMetadata

    def canonical_sha256(self) -> str:
        """Compute deterministic SHA-256 over key-sorted canonical JSON."""
        raw = json.dumps(
            self.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
        return hashlib.sha256(raw).hexdigest()


class NarratorVoiceConfig(BaseModel):
    """Immutable series/film voice lock persisted in PostgreSQL and ProductionPackageV2."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tts_provider: str = Field(min_length=1, max_length=64)
    tts_model: str = Field(default="", max_length=128)
    voice_profile_id: str = Field(min_length=1, max_length=128)
    voice_seed: int | None = Field(default=None, ge=0)
    voice_instructions: str = Field(default="", max_length=500)


class PropStateSnapshot(BaseModel):
    """Point-in-time state of a recurring prop inside a scene."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prop_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$")
    description: str = Field(min_length=3, max_length=300)
    location_id: str = Field(min_length=1, max_length=96)
    state: str = Field(min_length=1, max_length=120)
    holder: str | None = Field(default=None, max_length=120)


class VisualContinuitySpec(BaseModel):
    """Authoritative world, lighting, character, and prop visual continuity bible.

    Contains no hardcoded location or time-of-day defaults so every story explicitly
    defines its own world.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    primary_location_id: str = Field(min_length=1, max_length=96)
    primary_location_description: str = Field(min_length=3, max_length=500)
    environment_type: EnvironmentType
    time_of_day: TimeOfDay
    lighting_source: str = Field(default="", max_length=240)
    lighting_direction: str = Field(default="", max_length=160)
    lighting_intensity_and_temp: str = Field(default="", max_length=200)
    lighting_palette: str = Field(min_length=3, max_length=300)
    color_grade: str = Field(min_length=3, max_length=300)
    cinematic_style_anchor: str = Field(min_length=3, max_length=300)
    character_visual_signatures: dict[str, str] = Field(default_factory=dict)
    recurring_environment_details: tuple[str, ...] = Field(default_factory=tuple, max_length=20)
    recurring_prop_descriptions: dict[str, str] = Field(default_factory=dict)
    forbidden_visual_elements: tuple[str, ...] = Field(default_factory=tuple, max_length=30)
    reference_asset_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=10)
    series_visual_seed: int | None = Field(default=None, ge=0)


class SceneContinuityMetadata(BaseModel):
    """Per-scene continuity lock derived from the series bible and explicit story transitions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    location_id: str = Field(min_length=1, max_length=96)
    location_description: str = Field(default="", max_length=400)
    environment_type: EnvironmentType
    time_of_day: TimeOfDay
    lighting_override: str = Field(default="", max_length=300)
    characters_present: tuple[str, ...] = Field(default_factory=tuple, max_length=12)
    prop_states: tuple[PropStateSnapshot, ...] = Field(default_factory=tuple, max_length=16)
    transition_reason: str = Field(default="", max_length=300)
    reference_scene_index: int | None = Field(default=None, ge=0)
    reference_asset_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=8)


class SceneDirectiveV2(SceneDirective):
    """v2 scene directive carrying speaker identity and per-scene visual continuity metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    speaker: str = Field(default="NARRATOR", min_length=1, max_length=120)
    continuity: SceneContinuityMetadata | None = None


class ProductionPackageV2(BaseModel):
    """v2 contract adding locked narrator/character voices, visual bible, shot plans & <=300s."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["2.0"] = "2.0"
    workspace_id: uuid.UUID
    channel_id: uuid.UUID
    engine_type: Literal["FICTION", "TREND"]
    source_reference_id: str = Field(min_length=1, max_length=128)
    hook_text: str = Field(min_length=1, max_length=300)
    scenes: tuple[SceneDirectiveV2, ...] = Field(min_length=1, max_length=20)
    audio_mix: AudioMixDirective
    narrator: NarratorVoiceConfig
    character_voices: dict[str, NarratorVoiceConfig] = Field(default_factory=dict)
    visual_continuity: VisualContinuitySpec | None = None
    shot_plan_batch: ShotPlanBatch | None = None
    target_duration_sec: int = Field(default=60, ge=1, le=MAX_FILM_DURATION_SEC)
    max_film_duration_sec: int = Field(
        default=MAX_FILM_DURATION_SEC, ge=1, le=MAX_FILM_DURATION_SEC
    )
    publish_metadata: PublishMetadata

    @model_validator(mode="after")
    def _validate_v2_invariants(self) -> ProductionPackageV2:
        if self.target_duration_sec > self.max_film_duration_sec:
            msg = (
                f"target_duration_sec ({self.target_duration_sec}s) cannot exceed "
                f"max_film_duration_sec ({self.max_film_duration_sec}s)."
            )
            raise ValueError(msg)
        if self.audio_mix.voice_id.strip() != self.narrator.voice_profile_id.strip():
            msg = (
                f"audio_mix.voice_id ('{self.audio_mix.voice_id}') must match locked "
                f"narrator.voice_profile_id ('{self.narrator.voice_profile_id}')."
            )
            raise ValueError(msg)
        if self.shot_plan_batch is not None:
            expected_indices = sorted(s.scene_index for s in self.scenes)
            actual_indices = [s.scene_index for s in self.shot_plan_batch.shots]
            if actual_indices != expected_indices:
                msg = (
                    f"shot_plan_batch scene_index sequence ({actual_indices}) must match "
                    f"ProductionPackageV2 scenes in deterministic order ({expected_indices})."
                )
                raise ValueError(msg)
        return self

    def canonical_sha256(self) -> str:
        """Compute deterministic SHA-256 over key-sorted canonical JSON."""
        raw = json.dumps(
            self.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
        return hashlib.sha256(raw).hexdigest()


ProductionPackage = ProductionPackageV1 | ProductionPackageV2


def parse_production_package(raw: dict[str, Any]) -> ProductionPackage:
    """Validate and deserialize a v1 or v2 production package payload by `schema_version`."""
    version = str(raw.get("schema_version") or "1.0").strip()
    if version == "2.0":
        return ProductionPackageV2.model_validate(raw)
    if version == "1.0":
        return ProductionPackageV1.model_validate(raw)
    msg = f"Unsupported production package schema_version: '{version}'."
    raise ValueError(msg)
