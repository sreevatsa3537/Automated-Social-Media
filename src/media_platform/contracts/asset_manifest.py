"""Versioned AssetManifest (v1) for deterministic render provenance and reproducibility."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AssetInputRecord(BaseModel):
    """Provenance record for every input asset consumed during rendering."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["voice_tts", "word_alignment", "subtitles_ass", "scene_visual", "bgm", "sfx"]
    artifact_id: uuid.UUID
    object_key: str = Field(min_length=1, max_length=512)
    sha256_hash: str = Field(min_length=64, max_length=64)
    source_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="unspecified", min_length=1, max_length=64)
    params_hash: str = Field(min_length=64, max_length=64)


class RenderSpec(BaseModel):
    """Exact deterministic media encoding specification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ffmpeg_version: str = Field(min_length=1, max_length=128)
    video_encoder: Literal["h264_qsv", "libx264", "hevc_qsv", "h264_nvenc", "h264_amf"]
    width: int = Field(default=1080, ge=360, le=3840)
    height: int = Field(default=1920, ge=640, le=3840)
    fps: int = Field(default=30, ge=24, le=60)
    target_lufs: float = Field(default=-14.0, ge=-24.0, le=-10.0)
    filtergraph_sha256: str = Field(min_length=64, max_length=64)


class AssetManifestV1(BaseModel):
    """Complete lineage manifest required before any MP4 enters AWAITING_APPROVAL."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    manifest_schema_version: Literal["1.0"] = "1.0"
    workspace_id: uuid.UUID
    production_run_id: uuid.UUID
    platform_git_sha: str = Field(min_length=7, max_length=64)
    package_schema_version: Literal["1.0"] = "1.0"
    production_package_sha256: str = Field(min_length=64, max_length=64)
    inputs: tuple[AssetInputRecord, ...] = Field(min_length=1)
    render_spec: RenderSpec
    final_video_artifact_id: uuid.UUID
    final_video_sha256: str = Field(min_length=64, max_length=64)
    qa_report_sha256: str = Field(min_length=64, max_length=64)

    def canonical_sha256(self) -> str:
        """Compute deterministic SHA-256 over key-sorted canonical JSON."""
        raw = json.dumps(
            self.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()
