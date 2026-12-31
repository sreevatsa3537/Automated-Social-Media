"""Tenant-scoped PostgreSQL + ObjectStorage resolver for cross-episode visual references.

Lives in Control Plane (`media_platform.control`) so it can legally query `Artifact` rows via
SQLAlchemy and retrieve verified bytes from `ObjectStoragePort` without violating five-plane
AST boundaries. Production Plane depends only on `VisualReferenceResolverPort`.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.core.config import safe_resolve_path
from media_platform.core.errors import SecurityViolationError
from media_platform.core.logging import get_logger
from media_platform.db.models.core import Artifact
from media_platform.db.session import session_scope
from media_platform.ports.media import VisualReferenceCandidate
from media_platform.ports.storage import ObjectStoragePort

logger = get_logger(__name__)

_RASTER_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})


def _parse_reference_uuid(raw_ref: str) -> uuid.UUID | None:
    cleaned = raw_ref.strip()
    if not cleaned or any(sep in cleaned for sep in ("/", "\\", "..", ":")):
        return None
    try:
        return uuid.UUID(cleaned)
    except ValueError:
        return None


def _extract_object_key(artifact: Artifact) -> str | None:
    meta = artifact.provenance_metadata if isinstance(artifact.provenance_metadata, dict) else {}
    raw_key = meta.get("object_key")
    if isinstance(raw_key, str) and raw_key.strip():
        return raw_key.strip()
    uri = artifact.storage_uri.strip()
    if uri.startswith("s3://"):
        parts = uri[5:].split("/", 1)
        if len(parts) == 2 and parts[1].strip():
            return parts[1].strip()
    if uri.startswith("local://"):
        parts = uri[8:].split("/", 1)
        if len(parts) == 2 and parts[1].strip():
            return parts[1].strip()
    return None


def _to_str_dict(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(k).strip() and str(v).strip()}


def _to_str_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(x).strip() for x in raw if str(x).strip())


class PostgresVisualReferenceResolver:
    """Resolve tenant-scoped persisted `Artifact` reference images with SHA-256 verification."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        storage: ObjectStoragePort,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage

    def resolve_reference_artifacts(
        self,
        *,
        workspace_id: uuid.UUID,
        reference_asset_ids: Sequence[str],
        destination_dir: Path,
        series_slug: str | None = None,
        max_episode_number: int | None = None,
    ) -> tuple[VisualReferenceCandidate, ...]:
        """Load, verify, and stage persisted `scene_visual` reference assets for `workspace_id`."""
        if not reference_asset_ids:
            return ()

        valid_uuids: list[uuid.UUID] = []
        seen: set[uuid.UUID] = set()
        for raw_id in reference_asset_ids:
            parsed = _parse_reference_uuid(raw_id)
            if parsed is None:
                logger.warning(
                    "visual_reference_id_rejected_invalid_format",
                    workspace_id=str(workspace_id),
                    raw_reference_id=raw_id[:120],
                )
                continue
            if parsed not in seen:
                seen.add(parsed)
                valid_uuids.append(parsed)

        if not valid_uuids:
            return ()

        destination_dir.mkdir(parents=True, exist_ok=True)
        resolved_dir = destination_dir.resolve()

        with session_scope(self._session_factory) as session:
            rows = list(
                session.scalars(
                    select(Artifact).where(
                        Artifact.workspace_id == workspace_id,
                        Artifact.id.in_(valid_uuids),
                        Artifact.artifact_type == "scene_visual",
                    )
                )
            )

        rows_by_id = {row.id: row for row in rows}
        candidates: list[VisualReferenceCandidate] = []

        for art_id in valid_uuids:
            row = rows_by_id.get(art_id)
            if row is None:
                logger.warning(
                    "visual_reference_artifact_not_found_in_workspace",
                    workspace_id=str(workspace_id),
                    artifact_id=str(art_id),
                )
                continue

            meta = row.provenance_metadata if isinstance(row.provenance_metadata, dict) else {}
            art_series = str(meta.get("series_slug") or "").strip()
            if series_slug and art_series and art_series != series_slug:
                logger.warning(
                    "visual_reference_series_mismatch",
                    workspace_id=str(workspace_id),
                    artifact_id=str(art_id),
                    expected_series=series_slug,
                    actual_series=art_series,
                )
                continue

            raw_ep = meta.get("episode_number")
            art_ep: int | None = int(raw_ep) if isinstance(raw_ep, int) and raw_ep >= 1 else None
            if (
                max_episode_number is not None
                and art_ep is not None
                and art_ep >= max_episode_number
            ):
                logger.warning(
                    "visual_reference_future_episode_rejected",
                    workspace_id=str(workspace_id),
                    artifact_id=str(art_id),
                    artifact_episode=art_ep,
                    target_episode=max_episode_number,
                )
                continue

            object_key = _extract_object_key(row)
            if object_key is None or not self._storage.exists(object_key):
                logger.warning(
                    "visual_reference_object_missing_in_storage",
                    workspace_id=str(workspace_id),
                    artifact_id=str(art_id),
                    object_key=object_key or "",
                )
                continue

            ext = Path(object_key).suffix.lower() or ".png"
            if ext not in _RASTER_EXTENSIONS:
                logger.warning(
                    "visual_reference_unsupported_extension",
                    workspace_id=str(workspace_id),
                    artifact_id=str(art_id),
                    extension=ext,
                )
                continue

            dest_path = safe_resolve_path(resolved_dir, f"ref_{art_id.hex}{ext}")
            try:
                self._storage.download_file_verified(
                    object_key,
                    dest_path,
                    expected_sha256=row.sha256_hash.lower(),
                )
            except (SecurityViolationError, FileNotFoundError, OSError) as exc:
                logger.warning(
                    "visual_reference_download_verification_failed",
                    workspace_id=str(workspace_id),
                    artifact_id=str(art_id),
                    error=str(exc)[:300],
                )
                dest_path.unlink(missing_ok=True)
                continue

            raw_scene = meta.get("scene_index")
            art_scene = int(raw_scene) if isinstance(raw_scene, int) and raw_scene >= 0 else None
            recency = ((art_ep or 0) * 1000) + (art_scene or 0)
            shot_sha = str(meta.get("shot_plan_sha256") or "").strip().lower()
            candidates.append(
                VisualReferenceCandidate(
                    reference_id=str(art_id),
                    source_kind="cross_episode_artifact",
                    image_path=dest_path,
                    sha256_hash=row.sha256_hash.lower(),
                    scene_index=art_scene,
                    episode_number=art_ep,
                    series_slug=art_series,
                    location_id=str(meta.get("location_id") or "").strip(),
                    environment_type=str(meta.get("environment_type") or "").strip(),
                    time_of_day=str(meta.get("time_of_day") or "").strip(),
                    lighting_summary=str(meta.get("lighting_summary") or "").strip(),
                    characters_present=_to_str_tuple(meta.get("characters_present")),
                    wardrobe_anchors=_to_str_dict(meta.get("wardrobe_anchors")),
                    prop_states=_to_str_dict(meta.get("prop_states")),
                    shot_plan_sha256=shot_sha if len(shot_sha) == 64 else "",
                    recency_rank=recency,
                )
            )

        return tuple(candidates)
