"""PostgreSQL + ObjectStorage and in-memory implementations of ProductionCheckpointPort.

Reuses the existing `Artifact` table (`provenance_metadata["checkpoint"]`) and content-addressed
`ObjectStoragePort` — zero binary media in PostgreSQL, zero new tables, zero migrations.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.db.models.core import Artifact
from media_platform.db.session import session_scope
from media_platform.ports.checkpoint import (
    CheckpointStage,
    ProductionCheckpointRecord,
    RestoredCheckpoint,
)
from media_platform.ports.storage import ArtifactRef, ObjectStoragePort, validate_sha256_hex

logger = get_logger(__name__)

_CHECKPOINT_SCHEMA_VERSION = "1.0"


def _extract_checkpoint_blob(provenance: Any) -> dict[str, Any] | None:
    if not isinstance(provenance, dict):
        return None
    blob = provenance.get("checkpoint")
    return blob if isinstance(blob, dict) else None


class InMemoryProductionCheckpointStore:
    """Zero-DB checkpoint store enforcing identical tenant, fingerprint & SHA-256 verification."""

    def __init__(self, *, storage: ObjectStoragePort) -> None:
        self._storage = storage
        self._records: list[ProductionCheckpointRecord] = []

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
        validate_sha256_hex(step_fingerprint)
        validate_sha256_hex(artifact_ref.sha256_hash)
        if not self._storage.exists(artifact_ref.object_key):
            msg = (
                f"Refusing to persist checkpoint '{stage}': object_key "
                f"'{artifact_ref.object_key}' does not exist in storage."
            )
            raise ValidationGateError(msg)

        rec = ProductionCheckpointRecord(
            workspace_id=workspace_id,
            production_run_id=production_run_id,
            stage=stage,
            step_fingerprint=step_fingerprint.lower(),
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            object_key=artifact_ref.object_key,
            storage_uri=artifact_ref.storage_uri,
            sha256_hash=artifact_ref.sha256_hash.lower(),
            byte_size=artifact_ref.byte_size,
            metadata=dict(metadata or {}),
            qa_verified=bool(qa_verified),
        )
        if not any(existing.artifact_id == artifact_id for existing in self._records):
            self._records.append(rec)
        return rec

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
        norm_fp = validate_sha256_hex(step_fingerprint)
        for rec in reversed(self._records):
            if (
                rec.workspace_id != workspace_id
                or rec.production_run_id != production_run_id
                or rec.stage != stage
                or rec.step_fingerprint != norm_fp
                or rec.artifact_type != expected_artifact_type
            ):
                continue
            if require_qa_verified and not rec.qa_verified:
                continue
            if not self._storage.exists(rec.object_key):
                continue
            try:
                self._storage.download_file_verified(
                    rec.object_key,
                    destination_path,
                    expected_sha256=rec.sha256_hash,
                )
            except (SecurityViolationError, FileNotFoundError, OSError) as exc:
                logger.warning(
                    "checkpoint_restore_failed_verification",
                    stage=stage,
                    artifact_id=str(rec.artifact_id),
                    error=str(exc)[:300],
                )
                destination_path.unlink(missing_ok=True)
                continue
            return RestoredCheckpoint(record=rec, local_path=destination_path)
        return None


class PostgresProductionCheckpointStore:
    """PostgreSQL `Artifact` + `ObjectStoragePort` resumable checkpoint adapter."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        storage: ObjectStoragePort,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage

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
        norm_fp = validate_sha256_hex(step_fingerprint)
        norm_sha = validate_sha256_hex(artifact_ref.sha256_hash)
        if not self._storage.exists(artifact_ref.object_key):
            msg = (
                f"Refusing to persist checkpoint '{stage}': object_key "
                f"'{artifact_ref.object_key}' does not exist in storage."
            )
            raise ValidationGateError(msg)

        meta_copy = dict(metadata or {})
        provenance: dict[str, Any] = {
            "object_key": artifact_ref.object_key,
            "checkpoint": {
                "version": _CHECKPOINT_SCHEMA_VERSION,
                "stage": stage,
                "step_fingerprint": norm_fp,
                "qa_verified": bool(qa_verified),
                "object_key": artifact_ref.object_key,
                "metadata": meta_copy,
            },
        }
        # Surface reference-relevant fields at top level for scene_visual cross-episode queries
        for ref_key in (
            "series_slug",
            "episode_number",
            "scene_index",
            "location_id",
            "environment_type",
            "time_of_day",
            "lighting_summary",
            "characters_present",
            "wardrobe_anchors",
            "prop_states",
            "shot_plan_sha256",
            "visual_sha256",
        ):
            if ref_key in meta_copy:
                provenance[ref_key] = meta_copy[ref_key]

        with session_scope(self._session_factory) as session:
            stmt = (
                pg_insert(Artifact)
                .values(
                    id=artifact_id,
                    workspace_id=workspace_id,
                    production_run_id=production_run_id,
                    artifact_type=artifact_type,
                    storage_uri=artifact_ref.storage_uri,
                    sha256_hash=norm_sha,
                    byte_size=artifact_ref.byte_size,
                    provenance_metadata=provenance,
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
            session.execute(stmt)

        return ProductionCheckpointRecord(
            workspace_id=workspace_id,
            production_run_id=production_run_id,
            stage=stage,
            step_fingerprint=norm_fp,
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            object_key=artifact_ref.object_key,
            storage_uri=artifact_ref.storage_uri,
            sha256_hash=norm_sha,
            byte_size=artifact_ref.byte_size,
            metadata=meta_copy,
            qa_verified=bool(qa_verified),
        )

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
        norm_fp = validate_sha256_hex(step_fingerprint)
        with session_scope(self._session_factory) as session:
            rows = list(
                session.scalars(
                    select(Artifact)
                    .where(
                        Artifact.workspace_id == workspace_id,
                        Artifact.production_run_id == production_run_id,
                        Artifact.artifact_type == expected_artifact_type,
                    )
                    .order_by(Artifact.created_at.desc())
                )
            )

        for row in rows:
            blob = _extract_checkpoint_blob(row.provenance_metadata)
            if blob is None:
                continue
            if blob.get("stage") != stage or blob.get("step_fingerprint") != norm_fp:
                continue
            qa_ok = bool(blob.get("qa_verified", False))
            if require_qa_verified and not qa_ok:
                continue

            object_key = str(blob.get("object_key") or "").strip()
            if not object_key and isinstance(row.provenance_metadata, dict):
                object_key = str(row.provenance_metadata.get("object_key") or "").strip()
            if not object_key or not self._storage.exists(object_key):
                continue

            try:
                self._storage.download_file_verified(
                    object_key,
                    destination_path,
                    expected_sha256=row.sha256_hash.lower(),
                )
            except (SecurityViolationError, FileNotFoundError, OSError) as exc:
                logger.warning(
                    "postgres_checkpoint_restore_verification_failed",
                    workspace_id=str(workspace_id),
                    production_run_id=str(production_run_id),
                    stage=stage,
                    artifact_id=str(row.id),
                    error=str(exc)[:300],
                )
                destination_path.unlink(missing_ok=True)
                continue

            raw_meta = blob.get("metadata")
            rec = ProductionCheckpointRecord(
                workspace_id=row.workspace_id,
                production_run_id=row.production_run_id,
                stage=stage,
                step_fingerprint=norm_fp,
                artifact_id=row.id,
                artifact_type=row.artifact_type,
                object_key=object_key,
                storage_uri=row.storage_uri,
                sha256_hash=row.sha256_hash.lower(),
                byte_size=row.byte_size,
                metadata=dict(raw_meta) if isinstance(raw_meta, dict) else {},
                qa_verified=qa_ok,
            )
            return RestoredCheckpoint(record=rec, local_path=destination_path)

        return None
