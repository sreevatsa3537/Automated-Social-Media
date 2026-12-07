"""Engine-agnostic, versioned ProductionPackage contract (v1).

Emitted by Content Plane engines (FictionEngine, TrendEngine) and consumed by Production Plane.
Must NEVER import from production/, adapters/, or db/.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SceneDirective(BaseModel):
    """Single visual/narration beat inside a Short."""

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
    """Canonical versioned contract handoff from Content Plane to Production Plane."""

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
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()
