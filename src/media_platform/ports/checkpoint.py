"""Production Plane artifact checkpoint port and immutable checkpoint contracts."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from media_platform.ports.storage import ArtifactRef, validate_sha256_hex

CheckpointStage = Literal[
    "tts",
    "alignment",
    "scene_visual",
    "visual_qa",
    "bgm",
    "audio_mix",
    "final_render",
]


class ProductionCheckpointRecord(BaseModel):
    """Immutable metadata record for one verified, content-addressed production stage."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: uuid.UUID
    production_run_id: uuid.UUID
    stage: CheckpointStage
    step_fingerprint: str = Field(min_length=64, max_length=64)
    artifact_id: uuid.UUID
    artifact_type: str = Field(min_length=1, max_length=48)
    object_key: str = Field(min_length=1, max_length=512)
    storage_uri: str = Field(min_length=1, max_length=512)
    sha256_hash: str = Field(min_length=64, max_length=64)
    byte_size: int = Field(ge=1)
    metadata: dict[str, Any] = Field(default_factory=dict)
    qa_verified: bool = True

    @model_validator(mode="after")
    def _validate_digests(self) -> ProductionCheckpointRecord:
        validate_sha256_hex(self.step_fingerprint)
        validate_sha256_hex(self.sha256_hash)
        return self


class RestoredCheckpoint(BaseModel):
    """Hash-verified local file restored from object storage for a matching checkpoint."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record: ProductionCheckpointRecord
    local_path: Path


class ProductionCheckpointPort(Protocol):
    """Port abstracting incremental checkpoint persistence & verified artifact restoration."""

    def restore_checkpoint(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        stage: CheckpointStage,
        step_fingerprint: str,
        expected_artifact_type: str,
        destination_path: Path,
        require_qa_verified: bool = False,
    ) -> RestoredCheckpoint | None:
        """Restore and SHA-256-verify a matching checkpoint into `destination_path`, or None."""
        ...

    def save_checkpoint(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        stage: CheckpointStage,
        step_fingerprint: str,
        artifact_id: uuid.UUID,
        artifact_type: str,
        artifact_ref: ArtifactRef,
        metadata: dict[str, Any] | None = None,
        qa_verified: bool = True,
    ) -> ProductionCheckpointRecord:
        """Persist an immutable checkpoint ONLY after the artifact is verified in object storage."""
        ...
