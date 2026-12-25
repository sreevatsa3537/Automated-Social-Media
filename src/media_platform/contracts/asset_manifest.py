"""Versioned AssetManifest (v1 & v2) for deterministic render & audio provenance."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ARTIFACT_ID_NAMESPACE = uuid.UUID("8f4c7b1e-5a2d-4c8f-9e3a-1b6d4e2f8a90")

AssetInputRole = Literal[
    "voice_tts",
    "word_alignment",
    "subtitles_ass",
    "scene_visual",
    "bgm",
    "sfx",
    "voice_master",
    "mixed_audio",
]


def derive_deterministic_artifact_id(
    *,
    workspace_id: uuid.UUID,
    production_run_id: uuid.UUID,
    role: str,
    slot: str,
    sha256_hash: str,
) -> uuid.UUID:
    """Derive a collision-resistant deterministic UUIDv5 scoped to workspace, run, role, and hash.

    - Identical retries of the same `(workspace_id, production_run_id)` with identical content bytes
      yield the exact same UUID and identical `AssetManifestV2.canonical_sha256()`.
    - Different workspaces, runs, or reworked content revisions (different `sha256_hash`) always
      produce distinct UUIDs.
    """
    norm_role = role.strip().lower()
    norm_slot = slot.strip().lower()
    norm_hash = sha256_hash.strip().lower()
    if not norm_role or not norm_slot or len(norm_hash) != 64:
        msg = (
            "derive_deterministic_artifact_id requires non-empty role/slot and a 64-char SHA-256."
        )
        raise ValueError(msg)
    name = f"{workspace_id}:{production_run_id}:{norm_role}:{norm_slot}:{norm_hash}"
    return uuid.uuid5(ARTIFACT_ID_NAMESPACE, name)


class AssetInputRecord(BaseModel):
    """Provenance record for every input or derived asset consumed during rendering."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: AssetInputRole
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


class AudioMixProvenance(BaseModel):
    """Explicit provenance of the derived voice master and two-pass mixed audio fed to FFmpeg."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    voice_master_artifact_id: uuid.UUID
    voice_master_object_key: str = Field(min_length=1, max_length=512)
    voice_master_sha256: str = Field(min_length=64, max_length=64)
    mixed_audio_artifact_id: uuid.UUID
    mixed_audio_object_key: str = Field(min_length=1, max_length=512)
    mixed_audio_storage_uri: str = Field(min_length=1, max_length=512)
    mixed_audio_sha256: str = Field(min_length=64, max_length=64)
    filtergraph_sha256: str = Field(min_length=64, max_length=64)
    target_lufs: float = Field(ge=-24.0, le=-10.0)
    bgm_volume: float = Field(ge=0.0, le=2.0)
    sample_rate_hz: int = Field(default=48_000, ge=8000, le=96000)
    duration_sec: float = Field(gt=0.0)
    pass1_input_i: float
    pass1_input_tp: float
    pass1_input_lra: float
    pass1_input_thresh: float
    pass1_target_offset: float


class AssetManifestV1(BaseModel):
    """Legacy v1 lineage manifest preserved strictly immutable for backward compatibility."""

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


class AssetManifestV2(BaseModel):
    """v2 lineage manifest adding explicit voice-master & mixed-audio provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    manifest_schema_version: Literal["2.0"] = "2.0"
    workspace_id: uuid.UUID
    production_run_id: uuid.UUID
    platform_git_sha: str = Field(min_length=7, max_length=64)
    package_schema_version: Literal["1.0"] = "1.0"
    production_package_sha256: str = Field(min_length=64, max_length=64)
    inputs: tuple[AssetInputRecord, ...] = Field(min_length=1)
    audio_mix: AudioMixProvenance
    render_spec: RenderSpec
    final_video_artifact_id: uuid.UUID
    final_video_sha256: str = Field(min_length=64, max_length=64)
    qa_report_sha256: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def _validate_audio_inputs_present(self) -> AssetManifestV2:
        roles = {item.role for item in self.inputs}
        if "voice_master" not in roles or "mixed_audio" not in roles:
            msg = "AssetManifestV2 inputs must include both 'voice_master' and 'mixed_audio' records."
            raise ValueError(msg)
        return self

    def canonical_sha256(self) -> str:
        """Compute deterministic SHA-256 over key-sorted canonical JSON."""
        raw = json.dumps(
            self.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()
