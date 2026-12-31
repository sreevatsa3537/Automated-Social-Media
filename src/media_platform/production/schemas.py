"""Strict Pydantic v2 schemas for the Phase 4 deterministic media production pipeline."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from media_platform.contracts.asset_manifest import AssetManifestV2
from media_platform.contracts.production_package import (
    NarratorVoiceConfig,
    SceneContinuityMetadata,
    VisualContinuitySpec,
)
from media_platform.contracts.shot_plan import ShotPlan
from media_platform.contracts.visual_qa import BatchVisualQAReport
from media_platform.core.constants import MAX_FILM_DURATION_SEC
from media_platform.ports.media import SceneVisualResult, VisualSemanticAuditReport
from media_platform.ports.storage import ArtifactRef, validate_sha256_hex
from media_platform.production.visual_validation import VisualValidationSummary


class PlannedScene(BaseModel):
    """Single scene directive normalized into deterministic timing and motion parameters."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    speaker: str = Field(default="NARRATOR", min_length=1, max_length=120)
    narration_text: str = Field(min_length=1, max_length=1200)
    visual_prompt: str = Field(min_length=1, max_length=4000)
    camera_motion: Literal["static", "zoom_in", "zoom_out", "pan_left", "pan_right"]
    transition_in: Literal["cut", "fade", "dissolve"]
    min_duration_sec: float = Field(gt=0.0, le=30.0)
    transition_duration_sec: float = Field(ge=0.0, le=2.0)
    continuity: SceneContinuityMetadata | None = None
    shot_plan: ShotPlan | None = None


class SceneBuildPlan(BaseModel):
    """Deterministic production plan derived from ProductionPackageV1 or ProductionPackageV2."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: uuid.UUID
    channel_id: uuid.UUID
    source_reference_id: str = Field(min_length=1, max_length=128)
    package_schema_version: Literal["1.0", "2.0"] = "1.0"
    production_package_sha256: str = Field(min_length=64, max_length=64)
    width: int = Field(default=1080, ge=360, le=3840)
    height: int = Field(default=1920, ge=640, le=3840)
    fps: int = Field(default=30, ge=24, le=60)
    voice_id: str = Field(min_length=1, max_length=128)
    narrator: NarratorVoiceConfig | None = None
    character_voices: dict[str, NarratorVoiceConfig] = Field(default_factory=dict)
    visual_continuity: VisualContinuitySpec | None = None
    target_duration_sec: int | None = Field(default=None, ge=1, le=MAX_FILM_DURATION_SEC)
    max_film_duration_sec: int = Field(
        default=MAX_FILM_DURATION_SEC, ge=1, le=MAX_FILM_DURATION_SEC
    )
    bgm_mood: str = Field(min_length=1, max_length=64)
    target_lufs: float = Field(ge=-24.0, le=-10.0)
    subtitle_margin_v: int = Field(ge=420, le=900)
    scenes: tuple[PlannedScene, ...] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _validate_plan(self) -> SceneBuildPlan:
        validate_sha256_hex(self.production_package_sha256)
        indices = [s.scene_index for s in self.scenes]
        if indices != list(range(len(self.scenes))):
            msg = f"Planned scenes must have contiguous indices 0..N-1, got {indices}."
            raise ValueError(msg)
        return self


class LoudnessStats(BaseModel):
    """Measured EBU R128 loudness stats returned by FFmpeg loudnorm Pass 1."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_i: float
    input_tp: float
    input_lra: float
    input_thresh: float
    target_offset: float


class AudioMixResult(BaseModel):
    """Two-pass sidechain-ducked, LUFS-normalized audio mix artifact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mixed_audio_path: Path
    duration_sec: float = Field(gt=0.0)
    sha256_hash: str = Field(min_length=64, max_length=64)
    target_lufs: float
    bgm_volume: float = Field(default=0.10, ge=0.0, le=2.0)
    sample_rate_hz: int = Field(default=48_000, ge=8000, le=96000)
    pass1_stats: LoudnessStats
    filtergraph_sha256: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def _validate_hashes(self) -> AudioMixResult:
        validate_sha256_hex(self.sha256_hash)
        validate_sha256_hex(self.filtergraph_sha256)
        return self


class RenderResult(BaseModel):
    """Rendered 9:16 MP4 output metadata and deterministic filtergraph provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    video_path: Path
    sha256_hash: str = Field(min_length=64, max_length=64)
    byte_size: int = Field(ge=1)
    ffmpeg_version: str = Field(min_length=1, max_length=128)
    video_encoder: Literal["h264_qsv", "libx264", "hevc_qsv", "h264_nvenc", "h264_amf"]
    width: int = Field(ge=360, le=3840)
    height: int = Field(ge=640, le=3840)
    fps: int = Field(ge=24, le=60)
    duration_sec: float = Field(gt=0.0)
    filtergraph_sha256: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def _validate_hashes(self) -> RenderResult:
        validate_sha256_hex(self.sha256_hash)
        validate_sha256_hex(self.filtergraph_sha256)
        return self


class TechnicalQAReport(BaseModel):
    """Structured ffprobe + EBU R128 + black/silence + <=300s duration technical QA verdict."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    failures: tuple[str, ...] = Field(default_factory=tuple)
    warnings: tuple[str, ...] = Field(default_factory=tuple)
    width: int = Field(ge=0)
    height: int = Field(ge=0)
    fps: float = Field(ge=0.0)
    video_codec: str = ""
    audio_codec: str = ""
    audio_sample_rate_hz: int = Field(default=0, ge=0)
    video_duration_sec: float = Field(default=0.0, ge=0.0)
    audio_duration_sec: float = Field(default=0.0, ge=0.0)
    av_sync_delta_ms: float = Field(default=0.0, ge=0.0)
    integrated_lufs: float | None = None
    black_total_sec: float = Field(default=0.0, ge=0.0)
    silence_max_sec: float = Field(default=0.0, ge=0.0)

    def canonical_sha256(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
        return hashlib.sha256(raw).hexdigest()


class ProductionResult(BaseModel):
    """Complete verified output of a deterministic MediaProductionPipeline execution."""

    model_config = ConfigDict(frozen=True)

    workspace_id: uuid.UUID
    production_run_id: uuid.UUID
    final_video_path: Path
    final_video_ref: ArtifactRef
    manifest_ref: ArtifactRef
    qa_report_ref: ArtifactRef
    voice_master_ref: ArtifactRef
    mixed_audio_ref: ArtifactRef
    manifest: AssetManifestV2
    manifest_sha256: str = Field(min_length=64, max_length=64)
    qa_report: TechnicalQAReport
    qa_report_sha256: str = Field(min_length=64, max_length=64)
    render_result: RenderResult
    uploaded_input_refs: tuple[ArtifactRef, ...]
    visual_validation: VisualValidationSummary | None = None
    visual_semantic_audit: VisualSemanticAuditReport | None = None
    visual_qa_report: BatchVisualQAReport | None = None
    visual_qa_report_ref: ArtifactRef | None = None
    contact_sheet_path: Path | None = None
    contact_sheet_ref: ArtifactRef | None = None
    contact_sheet_manifest_path: Path | None = None
    scene_visual_results: tuple[SceneVisualResult, ...] = Field(default_factory=tuple)
    scene_visual_provenance: dict[int, dict[str, Any]] = Field(default_factory=dict)

    def all_uploaded_object_keys(self) -> list[str]:
        """Return deduplicated sorted object keys uploaded during this production attempt."""
        keys = {
            self.final_video_ref.object_key,
            self.manifest_ref.object_key,
            self.qa_report_ref.object_key,
            self.voice_master_ref.object_key,
            self.mixed_audio_ref.object_key,
            *(ref.object_key for ref in self.uploaded_input_refs),
        }
        if self.contact_sheet_ref is not None:
            keys.add(self.contact_sheet_ref.object_key)
        if self.visual_qa_report_ref is not None:
            keys.add(self.visual_qa_report_ref.object_key)
        return sorted(keys)
