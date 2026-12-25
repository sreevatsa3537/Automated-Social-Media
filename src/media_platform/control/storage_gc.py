"""Safe retention-based garbage collector for unreferenced content-addressed storage objects.

Design invariants:
1. Never performs eager post-failure deletion (which could corrupt concurrent runs sharing identical
   content-addressed objects).
2. Builds the complete live reference set for a workspace from PostgreSQL `artifacts` rows
   (`provenance_metadata["object_key"]`, `provenance_metadata["referenced_object_keys"]`, and
   `storage_uri`).
3. Refuses deletion while any `Job` in the workspace is actively `LEASED` or `RUNNING` (unless the
   caller explicitly passes `allow_while_jobs_active=True` with protected keys), preventing races
   against in-flight pre-commit uploads.
4. Idempotent across repeated sweeps and emits an `AuditEvent` (`STORAGE_ORPHAN_GC`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.core import Artifact, AuditEvent, Job, JobStatus
from media_platform.db.session import session_scope
from media_platform.ports.storage import ObjectStoragePort

logger = get_logger(__name__)


def _extract_object_key_from_uri(storage_uri: str, workspace_prefix: str) -> str | None:
    if storage_uri.startswith("s3://"):
        parsed = urlparse(storage_uri)
        key = parsed.path.lstrip("/")
        return key if key.startswith(workspace_prefix) else None
    idx = storage_uri.find(workspace_prefix)
    if idx != -1:
        return storage_uri[idx:]
    return None


class GarbageCollectionReport(BaseModel):
    """Structured summary of a workspace-scoped orphan object GC sweep."""

    model_config = ConfigDict(frozen=True)

    workspace_id: uuid.UUID
    dry_run: bool
    skipped_active_jobs: bool
    active_job_count: int
    scanned_count: int
    referenced_count: int
    orphan_keys: tuple[str, ...]
    deleted_keys: tuple[str, ...]


class ArtifactGarbageCollector:
    """Control Plane retention GC reconciling PostgreSQL `Artifact` rows against ObjectStoragePort."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        storage: ObjectStoragePort,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage

    def collect_referenced_keys_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
    ) -> set[str]:
        """Collect every object key referenced by committed Artifact rows in `workspace_id`."""
        ws_prefix = f"workspaces/{workspace_id}/artifacts/"
        referenced: set[str] = set()
        rows = session.scalars(select(Artifact).where(Artifact.workspace_id == workspace_id))
        for art in rows:
            meta = art.provenance_metadata
            if isinstance(meta, dict):
                direct_key = meta.get("object_key")
                if isinstance(direct_key, str) and direct_key.startswith(ws_prefix):
                    referenced.add(direct_key)
                ref_list = meta.get("referenced_object_keys")
                if isinstance(ref_list, list):
                    for item in ref_list:
                        if isinstance(item, str) and item.startswith(ws_prefix):
                            referenced.add(item)
            uri_key = _extract_object_key_from_uri(art.storage_uri, ws_prefix)
            if uri_key is not None:
                referenced.add(uri_key)
        return referenced

    def sweep_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        candidate_keys: Collection[str] | None = None,
        protected_keys: Collection[str] = (),
        dry_run: bool = False,
        allow_while_jobs_active: bool = False,
        actor: str = "system:storage_gc",
    ) -> GarbageCollectionReport:
        """Identify and (unless `dry_run`) idempotently delete unreferenced workspace objects."""
        ws_prefix = f"workspaces/{workspace_id}/artifacts/"
        if candidate_keys is None:
            scanned = sorted(self._storage.list_object_keys(ws_prefix))
        else:
            scanned = sorted({k for k in candidate_keys if k.startswith(ws_prefix)})

        with session_scope(self._session_factory) as session:
            active_jobs = int(
                session.scalar(
                    select(func.count(Job.id)).where(
                        Job.workspace_id == workspace_id,
                        Job.status.in_([JobStatus.LEASED.value, JobStatus.RUNNING.value]),
                    )
                )
                or 0
            )
            referenced = self.collect_referenced_keys_in_session(session, workspace_id=workspace_id)

        if active_jobs > 0 and not allow_while_jobs_active:
            with bind_log_context(workspace_id=workspace_id):
                logger.info(
                    "storage_gc_deferred_active_jobs",
                    active_job_count=active_jobs,
                    scanned_count=len(scanned),
                )
            return GarbageCollectionReport(
                workspace_id=workspace_id,
                dry_run=dry_run,
                skipped_active_jobs=True,
                active_job_count=active_jobs,
                scanned_count=len(scanned),
                referenced_count=len(referenced),
                orphan_keys=(),
                deleted_keys=(),
            )

        protected = set(protected_keys)
        orphans = sorted(k for k in scanned if k not in referenced and k not in protected)
        deleted: list[str] = []

        if not dry_run and orphans:
            # Re-verify PostgreSQL references & active jobs right before deleting to minimize race window
            with session_scope(self._session_factory) as session:
                live_active = int(
                    session.scalar(
                        select(func.count(Job.id)).where(
                            Job.workspace_id == workspace_id,
                            Job.status.in_([JobStatus.LEASED.value, JobStatus.RUNNING.value]),
                        )
                    )
                    or 0
                )
                if live_active > 0 and not allow_while_jobs_active:
                    return GarbageCollectionReport(
                        workspace_id=workspace_id,
                        dry_run=dry_run,
                        skipped_active_jobs=True,
                        active_job_count=live_active,
                        scanned_count=len(scanned),
                        referenced_count=len(referenced),
                        orphan_keys=(),
                        deleted_keys=(),
                    )
                live_referenced = self.collect_referenced_keys_in_session(
                    session, workspace_id=workspace_id
                )

            safe_orphans = [k for k in orphans if k not in live_referenced and k not in protected]
            for key in safe_orphans:
                self._storage.delete_object(key)
                deleted.append(key)

            if deleted:
                with session_scope(self._session_factory) as session:
                    session.add(
                        AuditEvent(
                            workspace_id=workspace_id,
                            actor=actor.strip()[:128] or "system:storage_gc",
                            event_type="STORAGE_ORPHAN_GC",
                            resource_type="workspace",
                            resource_id=str(workspace_id),
                            details_json={
                                "deleted_count": len(deleted),
                                "deleted_keys": deleted[:100],
                                "scanned_count": len(scanned),
                                "referenced_count": len(live_referenced),
                            },
                        )
                    )

        with bind_log_context(workspace_id=workspace_id):
            logger.info(
                "storage_gc_completed",
                dry_run=dry_run,
                scanned_count=len(scanned),
                referenced_count=len(referenced),
                orphan_count=len(orphans),
                deleted_count=len(deleted),
            )
        return GarbageCollectionReport(
            workspace_id=workspace_id,
            dry_run=dry_run,
            skipped_active_jobs=False,
            active_job_count=active_jobs,
            scanned_count=len(scanned),
            referenced_count=len(referenced),
            orphan_keys=tuple(orphans),
            deleted_keys=tuple(deleted),
        )
