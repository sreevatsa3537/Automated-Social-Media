"""Single-laptop MediaRenderWorker loop wired to PostgresJobQueue, WorkerRegistry, and Pipeline.

Key reliability & security invariants:
1. Disk admission guard prevents claiming render jobs when free scratch space is below threshold.
2. Serialized authenticated claim executes `WorkerRegistryService.authenticate_worker_in_session`
   (`FOR UPDATE`) and `PostgresJobQueue.claim_next_job_in_session` in the same DB transaction.
3. Strict ProductionRun <-> ProductionPackage (v1/v2) binding: loads `ProductionRun` + `Channel`,
   verifies `workspace_id`, `channel_id`, and `engine_type`, treats persisted
   `run.production_package` as authoritative immutable settings snapshot when present, and fails
   closed if `leased.payload` carries a conflicting package digest.
4. Admin ProviderPolicy & narrator provider consistency enforcement: rejects any visual/TTS/aligner
   provider not on the Admin allowlist AND rejects V2 packages whose locked narrator/character
   `tts_provider` disagrees with the worker's active TTS engine BEFORE execution.
5. Background lease heartbeat thread extends leases AND cooperatively signals a shared
   `CancellationToken` on operator cancellation or lease loss so active pipeline stages & FFmpeg
   subprocesses abort promptly without committing artifacts.
6. Atomic Unit-of-Work commit verifies fencing token via `complete_job_in_session`, upserts
   deterministic UUIDv5 `Artifact` rows (`final_video`, `asset_manifest`, `qa_report`, including
   complete `referenced_object_keys` for safe orphan GC), and advances `ProductionRun` to
   `AWAITING_APPROVAL` inside ONE PostgreSQL transaction.
7. Continuous `run_forever()` is strictly memory-bounded via counters + `deque(maxlen=...)`.
8. Isolated per-attempt scratch directory is always cleaned up in a `finally:` block.
"""

from __future__ import annotations

import contextlib
import hmac
import shutil
import threading
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from media_platform.contracts.asset_manifest import derive_deterministic_artifact_id
from media_platform.contracts.production_package import (
    ProductionPackage,
    ProductionPackageV2,
    parse_production_package,
)
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.provider_policy import (
    POLICY_CONFIG_KEY,
    ProviderPolicy,
    enforce_provider_allowed,
)
from media_platform.control.runs import ProductionRunLifecycleService
from media_platform.control.workers import WorkerRegistryService
from media_platform.core.config import safe_resolve_path
from media_platform.core.constants import MAX_FILM_DURATION_SEC
from media_platform.core.errors import (
    BudgetEnforcementError,
    PlatformError,
    SecurityViolationError,
    ValidationGateError,
)
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.core import (
    Artifact,
    Channel,
    JobStatus,
    ProductionRun,
    ProductionRunStatus,
    WorkerStatus,
)
from media_platform.db.session import session_scope
from media_platform.ports.queue import LeasedJob
from media_platform.production.cancellation import CancellationToken, ProductionCancelledError
from media_platform.production.pipeline import MediaProductionPipeline
from media_platform.production.schemas import ProductionResult
from media_platform.worker.probe import WorkerHardwareProbe, probe_worker_hardware

logger = get_logger(__name__)

RENDER_SHORT_JOB_TYPE = "RENDER_SHORT"
DEFAULT_MAX_RETAINED_OUTCOMES = 50

_TTS_PROVIDER_ALIASES: dict[str, str] = {
    "local_voicestudio_tts": "voicestudio",
    "local_kokoro_onnx": "kokoro",
    "local_piper_tts": "piper",
    "local_synthetic_tts": "synthetic",
}


def _normalize_tts_provider(raw: str) -> str:
    cleaned = raw.strip().lower()
    return _TTS_PROVIDER_ALIASES.get(cleaned, cleaned)


class WorkerExecutionOutcome(BaseModel):
    """Structured outcome of processing a single leased render job."""

    model_config = ConfigDict(frozen=True)

    job_id: uuid.UUID
    workspace_id: uuid.UUID
    production_run_id: uuid.UUID
    fencing_token: int
    outcome: Literal["SUCCEEDED", "FAILED_RETRYABLE", "DEAD_LETTER", "CANCELLED", "LEASE_LOST"]
    final_video_artifact_id: uuid.UUID | None = None
    final_video_sha256: str | None = None
    manifest_sha256: str | None = None
    error_message: str | None = None


class WorkerRunSummary(BaseModel):
    """Memory-bounded summary returned by `MediaRenderWorker.run_forever()`."""

    model_config = ConfigDict(frozen=True)

    total_processed: int = Field(default=0, ge=0)
    succeeded_count: int = Field(default=0, ge=0)
    failed_retryable_count: int = Field(default=0, ge=0)
    dead_letter_count: int = Field(default=0, ge=0)
    cancelled_count: int = Field(default=0, ge=0)
    lease_lost_count: int = Field(default=0, ge=0)
    recent_outcomes: tuple[WorkerExecutionOutcome, ...] = Field(default_factory=tuple)


class _LeaseHeartbeatLoop:
    """Background daemon thread extending a job lease and triggering cooperative cancellation."""

    def __init__(
        self,
        *,
        job_queue: PostgresJobQueue,
        leased: LeasedJob,
        worker_id: uuid.UUID,
        lease_seconds: int,
        interval_seconds: float,
        cancellation_token: CancellationToken,
    ) -> None:
        self._job_queue = job_queue
        self._leased = leased
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds
        self._interval = max(0.05, min(interval_seconds, lease_seconds / 3.0))
        self._cancellation_token = cancellation_token
        self._stop_event = threading.Event()
        self.cancelled_event = threading.Event()
        self.lease_lost_event = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"hb-{leased.job_id.hex[:8]}",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def _run(self) -> None:
        while not self._stop_event.wait(timeout=self._interval):
            try:
                hb = self._job_queue.heartbeat_job(
                    job_id=self._leased.job_id,
                    worker_id=self._worker_id,
                    fencing_token=self._leased.fencing_token,
                    lease_seconds=self._lease_seconds,
                )
            except SecurityViolationError as exc:
                self.lease_lost_event.set()
                self._cancellation_token.cancel(f"Lease lost or revoked: {exc}")
                return
            except Exception as exc:
                logger.warning(
                    "worker_lease_heartbeat_error",
                    job_id=str(self._leased.job_id),
                    error=str(exc)[:300],
                )
                continue

            if hb.should_cancel:
                self.cancelled_event.set()
                self._cancellation_token.cancel("Job cancelled by operator.")
                return


class MediaRenderWorker:
    """Single-laptop execution worker claiming RENDER_SHORT jobs and committing verified MP4s."""

    def __init__(
        self,
        *,
        worker_id: uuid.UUID,
        bearer_token: SecretStr,
        session_factory: sessionmaker[Session],
        job_queue: PostgresJobQueue,
        worker_registry: WorkerRegistryService,
        run_lifecycle: ProductionRunLifecycleService,
        pipeline: MediaProductionPipeline,
        scratch_dir: Path,
        lease_seconds: int = 180,
        heartbeat_interval_seconds: float = 30.0,
        min_free_disk_gb: float = 2.0,
        prefer_qsv: bool = True,
        keep_scratch_on_failure: bool = False,
        active_visual_provider: str | None = None,
        active_tts_provider: str | None = None,
        active_aligner_provider: str | None = None,
        allow_paid_inference: bool = False,
    ) -> None:
        if lease_seconds < 10:
            msg = f"lease_seconds must be >= 10, got {lease_seconds}."
            raise ValueError(msg)
        if min_free_disk_gb < 0.0:
            msg = f"min_free_disk_gb must be >= 0.0, got {min_free_disk_gb}."
            raise ValueError(msg)

        self._worker_id = worker_id
        self._bearer_token = bearer_token
        self._session_factory = session_factory
        self._job_queue = job_queue
        self._worker_registry = worker_registry
        self._run_lifecycle = run_lifecycle
        self._pipeline = pipeline
        self._scratch_dir = scratch_dir.resolve()
        self._lease_seconds = lease_seconds
        self._heartbeat_interval_seconds = heartbeat_interval_seconds
        self._min_free_disk_gb = min_free_disk_gb
        self._prefer_qsv = prefer_qsv
        self._keep_scratch_on_failure = keep_scratch_on_failure
        self._active_visual_provider = active_visual_provider
        self._active_tts_provider = active_tts_provider
        self._active_aligner_provider = active_aligner_provider
        self._allow_paid_inference = allow_paid_inference
        self._actor = f"worker:{worker_id}"

    def check_disk_admission(self) -> tuple[bool, float]:
        """Verify free disk space at `scratch_dir` meets the admission floor."""
        self._scratch_dir.mkdir(parents=True, exist_ok=True)
        disk = shutil.disk_usage(self._scratch_dir)
        free_gb = round(disk.free / float(1024**3), 2)
        return free_gb >= self._min_free_disk_gb, free_gb

    def report_hardware_probe(self, *, revive_offline: bool = False) -> WorkerHardwareProbe:
        """Probe local hardware and report declared capabilities via authenticated heartbeat."""
        probe = probe_worker_hardware(
            scratch_dir=self._scratch_dir,
            test_qsv_live=self._prefer_qsv,
        )
        self._worker_registry.heartbeat_worker(
            worker_id=self._worker_id,
            raw_token=self._bearer_token.get_secret_value(),
            declared_capabilities=probe.declared_capabilities,
            probe_version=probe.probe_version,
            hardware_specs=probe.hardware_specs,
            revive_offline=revive_offline,
        )
        return probe

    def _validate_package_dict(self, raw_pkg: Any, *, source: str) -> ProductionPackage:
        if not isinstance(raw_pkg, dict):
            msg = f"Expected dict for ProductionPackage from {source}."
            raise ValidationGateError(msg)
        try:
            return parse_production_package(raw_pkg)
        except (ValidationError, ValueError) as exc:
            msg = f"Invalid ProductionPackage from {source}: {exc}"
            raise ValidationGateError(msg) from exc

    def _enforce_channel_provider_policy(self, channel_config: Any) -> None:
        """Enforce Admin ProviderPolicy stored in `channel.config_json` before execution."""
        if not isinstance(channel_config, dict) or POLICY_CONFIG_KEY not in channel_config:
            return
        policy = ProviderPolicy.model_validate(channel_config[POLICY_CONFIG_KEY])
        if self._active_visual_provider:
            enforce_provider_allowed(
                policy,
                capability="visual",
                provider=self._active_visual_provider,
                allow_paid_inference=self._allow_paid_inference,
            )
        if self._active_tts_provider:
            enforce_provider_allowed(
                policy,
                capability="tts",
                provider=self._active_tts_provider,
                allow_paid_inference=self._allow_paid_inference,
            )
        if self._active_aligner_provider:
            enforce_provider_allowed(
                policy,
                capability="aligner",
                provider=self._active_aligner_provider,
                allow_paid_inference=self._allow_paid_inference,
            )

    def _enforce_package_narrator_provider(
        self,
        package: ProductionPackage,
        channel_config: Any,
    ) -> None:
        """Verify V2 locked narrator/character TTS providers match worker & Admin policy."""
        if not isinstance(package, ProductionPackageV2):
            return

        voice_entries = [
            ("narrator", package.narrator),
            *((f"character:{name}", cfg) for name, cfg in package.character_voices.items()),
        ]

        if self._active_tts_provider:
            active_norm = _normalize_tts_provider(self._active_tts_provider)
            for label, cfg in voice_entries:
                req_norm = _normalize_tts_provider(cfg.tts_provider)
                if req_norm not in {"", "configured"} and req_norm != active_norm:
                    msg = (
                        f"ProductionPackageV2 {label} requires tts_provider='{req_norm}', "
                        f"but worker is configured with '{active_norm}'."
                    )
                    raise ValidationGateError(
                        msg,
                        context={
                            "voice_role": label,
                            "requested_tts_provider": req_norm,
                            "active_tts_provider": active_norm,
                        },
                    )

        if isinstance(channel_config, dict) and POLICY_CONFIG_KEY in channel_config:
            policy = ProviderPolicy.model_validate(channel_config[POLICY_CONFIG_KEY])
            for _label, cfg in voice_entries:
                req_norm = _normalize_tts_provider(cfg.tts_provider)
                if req_norm not in {"", "configured"}:
                    enforce_provider_allowed(
                        policy,
                        capability="tts",
                        provider=req_norm,
                        allow_paid_inference=self._allow_paid_inference,
                    )

    def _load_package_for_job(self, leased: LeasedJob) -> ProductionPackage:
        """Load immutable ProductionPackage (v1/v2) strictly bound to ProductionRun & Channel."""
        with session_scope(self._session_factory) as session:
            run = session.scalar(
                select(ProductionRun).where(
                    ProductionRun.workspace_id == leased.workspace_id,
                    ProductionRun.id == leased.production_run_id,
                )
            )
            if run is None:
                msg = (
                    f"ProductionRun {leased.production_run_id} not found in workspace "
                    f"{leased.workspace_id}."
                )
                raise ValidationGateError(
                    msg,
                    context={
                        "workspace_id": str(leased.workspace_id),
                        "production_run_id": str(leased.production_run_id),
                    },
                )

            channel = session.scalar(
                select(Channel).where(
                    Channel.workspace_id == leased.workspace_id,
                    Channel.id == run.channel_id,
                )
            )
            if channel is None:
                msg = (
                    f"ProductionRun channel {run.channel_id} not found in workspace "
                    f"{leased.workspace_id}."
                )
                raise SecurityViolationError(msg)

            run_ws_id = run.workspace_id
            run_ch_id = run.channel_id
            run_engine = run.engine_type.strip().upper()
            persisted_raw = run.production_package
            channel_config = dict(channel.config_json) if isinstance(channel.config_json, dict) else {}

        self._enforce_channel_provider_policy(channel_config)

        payload_raw = leased.payload.get("production_package")
        persisted_pkg = (
            self._validate_package_dict(persisted_raw, source="ProductionRun.production_package")
            if persisted_raw is not None
            else None
        )
        payload_pkg = (
            self._validate_package_dict(payload_raw, source="Job.payload.production_package")
            if payload_raw is not None
            else None
        )

        if persisted_pkg is not None and payload_pkg is not None:
            persisted_sha = persisted_pkg.canonical_sha256()
            payload_sha = payload_pkg.canonical_sha256()
            if not hmac.compare_digest(persisted_sha, payload_sha):
                pkg_label = type(persisted_pkg).__name__
                msg = (
                    f"Conflicting {pkg_label} digest for run {leased.production_run_id}: "
                    "job payload package differs from authoritative ProductionRun.production_package."
                )
                raise SecurityViolationError(
                    msg,
                    context={
                        "production_run_id": str(leased.production_run_id),
                        "persisted_sha256": persisted_sha,
                        "payload_sha256": payload_sha,
                    },
                )
            package = persisted_pkg
        elif persisted_pkg is not None:
            package = persisted_pkg
        elif payload_pkg is not None:
            package = payload_pkg
        else:
            msg = (
                f"Job {leased.job_id} missing ProductionPackage in both "
                "ProductionRun.production_package and job payload."
            )
            raise ValidationGateError(msg)

        if isinstance(package, ProductionPackageV2) and (
            package.max_film_duration_sec > MAX_FILM_DURATION_SEC
        ):
            msg = (
                f"Package max_film_duration_sec ({package.max_film_duration_sec}s) exceeds "
                f"hard cap ({MAX_FILM_DURATION_SEC}s)."
            )
            raise ValidationGateError(msg)

        self._enforce_package_narrator_provider(package, channel_config)

        if package.workspace_id != run_ws_id or package.workspace_id != leased.workspace_id:
            msg = (
                "Cross-workspace ProductionPackage mismatch: "
                f"package.workspace_id={package.workspace_id} != run.workspace_id={run_ws_id}"
            )
            raise SecurityViolationError(msg)

        if package.channel_id != run_ch_id:
            msg = (
                "ProductionPackage channel mismatch: "
                f"package.channel_id={package.channel_id} != run.channel_id={run_ch_id}"
            )
            raise SecurityViolationError(
                msg,
                context={
                    "production_run_id": str(leased.production_run_id),
                    "package_channel_id": str(package.channel_id),
                    "run_channel_id": str(run_ch_id),
                },
            )

        if package.engine_type.strip().upper() != run_engine:
            msg = (
                "ProductionPackage engine_type mismatch: "
                f"package.engine_type='{package.engine_type}' != run.engine_type='{run_engine}'"
            )
            raise ValidationGateError(
                msg,
                context={
                    "production_run_id": str(leased.production_run_id),
                    "package_engine_type": package.engine_type,
                    "run_engine_type": run_engine,
                },
            )

        with session_scope(self._session_factory) as session:
            pkg_channel = session.scalar(
                select(Channel).where(
                    Channel.workspace_id == package.workspace_id,
                    Channel.id == package.channel_id,
                )
            )
            if pkg_channel is None:
                msg = (
                    f"Package channel {package.channel_id} does not belong to workspace "
                    f"{package.workspace_id}."
                )
                raise SecurityViolationError(msg)

        return package

    def _advance_run_to_rendering(self, leased: LeasedJob) -> None:
        """Advance ProductionRun cleanly into RENDERING from any valid pre-render state."""
        with session_scope(self._session_factory) as session:
            run = session.scalar(
                select(ProductionRun)
                .where(
                    ProductionRun.workspace_id == leased.workspace_id,
                    ProductionRun.id == leased.production_run_id,
                )
                .with_for_update()
            )
            if run is None:
                msg = f"ProductionRun {leased.production_run_id} not found."
                raise ValidationGateError(msg)

            status = ProductionRunStatus(run.status)
            steps_by_status: dict[ProductionRunStatus, tuple[ProductionRunStatus, ...]] = {
                ProductionRunStatus.CREATED: (
                    ProductionRunStatus.SCRIPTING,
                    ProductionRunStatus.PRODUCING_ASSETS,
                    ProductionRunStatus.RENDERING,
                ),
                ProductionRunStatus.SCRIPTING: (
                    ProductionRunStatus.PRODUCING_ASSETS,
                    ProductionRunStatus.RENDERING,
                ),
                ProductionRunStatus.PAUSED_BUDGET_LIMIT: (
                    ProductionRunStatus.PRODUCING_ASSETS,
                    ProductionRunStatus.RENDERING,
                ),
                ProductionRunStatus.FAILED: (
                    ProductionRunStatus.PRODUCING_ASSETS,
                    ProductionRunStatus.RENDERING,
                ),
                ProductionRunStatus.AWAITING_APPROVAL: (
                    ProductionRunStatus.PRODUCING_ASSETS,
                    ProductionRunStatus.RENDERING,
                ),
                ProductionRunStatus.PRODUCING_ASSETS: (ProductionRunStatus.RENDERING,),
                ProductionRunStatus.QA_CHECK: (ProductionRunStatus.RENDERING,),
                ProductionRunStatus.RENDERING: (),
            }
            if status not in steps_by_status:
                msg = f"Cannot execute RENDER_SHORT for ProductionRun in status '{status.value}'."
                raise ValidationGateError(msg)

            for next_status in steps_by_status[status]:
                self._run_lifecycle.transition_run_in_session(
                    session,
                    workspace_id=leased.workspace_id,
                    production_run_id=leased.production_run_id,
                    target_status=next_status,
                    actor=self._actor,
                    reason=f"worker claimed job {leased.job_id}",
                )

    def _upsert_artifact_idempotent_in_session(
        self,
        session: Session,
        *,
        artifact_id: uuid.UUID,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        artifact_type: str,
        storage_uri: str,
        sha256_hash: str,
        byte_size: int,
        provenance_metadata: dict[str, Any],
    ) -> None:
        stmt = (
            pg_insert(Artifact)
            .values(
                id=artifact_id,
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                artifact_type=artifact_type,
                storage_uri=storage_uri,
                sha256_hash=sha256_hash,
                byte_size=byte_size,
                provenance_metadata=provenance_metadata,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        session.execute(stmt)

    def _commit_artifacts_and_complete_uow(
        self,
        *,
        leased: LeasedJob,
        result: ProductionResult,
    ) -> None:
        """Atomically verify fencing token, record deterministic Artifact rows, complete & advance."""
        with session_scope(self._session_factory) as session:
            self._job_queue.complete_job_in_session(
                session,
                job_id=leased.job_id,
                worker_id=self._worker_id,
                fencing_token=leased.fencing_token,
            )

            common_provenance: dict[str, Any] = {
                "job_id": str(leased.job_id),
                "worker_id": str(self._worker_id),
                "fencing_token": leased.fencing_token,
                "manifest_schema_version": result.manifest.manifest_schema_version,
                "manifest_sha256": result.manifest_sha256,
            }
            manifest_artifact_id = derive_deterministic_artifact_id(
                workspace_id=leased.workspace_id,
                production_run_id=leased.production_run_id,
                role="asset_manifest",
                slot="final",
                sha256_hash=result.manifest_ref.sha256_hash,
            )
            qa_artifact_id = derive_deterministic_artifact_id(
                workspace_id=leased.workspace_id,
                production_run_id=leased.production_run_id,
                role="qa_report",
                slot="final",
                sha256_hash=result.qa_report_ref.sha256_hash,
            )

            self._upsert_artifact_idempotent_in_session(
                session,
                artifact_id=result.manifest.final_video_artifact_id,
                workspace_id=leased.workspace_id,
                production_run_id=leased.production_run_id,
                artifact_type="final_video",
                storage_uri=result.final_video_ref.storage_uri,
                sha256_hash=result.final_video_ref.sha256_hash,
                byte_size=result.final_video_ref.byte_size,
                provenance_metadata={
                    **common_provenance,
                    "object_key": result.final_video_ref.object_key,
                    "video_encoder": result.render_result.video_encoder,
                    "duration_sec": result.render_result.duration_sec,
                    "mixed_audio_sha256": result.mixed_audio_ref.sha256_hash,
                    "mixed_audio_object_key": result.mixed_audio_ref.object_key,
                },
            )
            self._upsert_artifact_idempotent_in_session(
                session,
                artifact_id=manifest_artifact_id,
                workspace_id=leased.workspace_id,
                production_run_id=leased.production_run_id,
                artifact_type="asset_manifest",
                storage_uri=result.manifest_ref.storage_uri,
                sha256_hash=result.manifest_ref.sha256_hash,
                byte_size=result.manifest_ref.byte_size,
                provenance_metadata={
                    **common_provenance,
                    "object_key": result.manifest_ref.object_key,
                    "referenced_object_keys": result.all_uploaded_object_keys(),
                },
            )
            self._upsert_artifact_idempotent_in_session(
                session,
                artifact_id=qa_artifact_id,
                workspace_id=leased.workspace_id,
                production_run_id=leased.production_run_id,
                artifact_type="qa_report",
                storage_uri=result.qa_report_ref.storage_uri,
                sha256_hash=result.qa_report_ref.sha256_hash,
                byte_size=result.qa_report_ref.byte_size,
                provenance_metadata={
                    **common_provenance,
                    "object_key": result.qa_report_ref.object_key,
                    "qa_passed": result.qa_report.passed,
                },
            )
            session.flush()

            self._run_lifecycle.transition_run_in_session(
                session,
                workspace_id=leased.workspace_id,
                production_run_id=leased.production_run_id,
                target_status=ProductionRunStatus.QA_CHECK,
                actor=self._actor,
                reason="render finished, QA passed",
                qa_report=result.qa_report.model_dump(mode="json"),
            )
            self._run_lifecycle.transition_run_in_session(
                session,
                workspace_id=leased.workspace_id,
                production_run_id=leased.production_run_id,
                target_status=ProductionRunStatus.AWAITING_APPROVAL,
                actor=self._actor,
                reason=(
                    f"ready for human review (video_sha256={result.final_video_ref.sha256_hash})"
                ),
            )

    def _mark_run_failed_best_effort(self, leased: LeasedJob, error_msg: str) -> None:
        with contextlib.suppress(Exception), session_scope(self._session_factory) as session:
            run = session.scalar(
                select(ProductionRun).where(
                    ProductionRun.workspace_id == leased.workspace_id,
                    ProductionRun.id == leased.production_run_id,
                )
            )
            if run is not None and ProductionRunStatus(run.status) not in {
                ProductionRunStatus.PUBLISHED,
                ProductionRunStatus.FAILED,
            }:
                self._run_lifecycle.transition_run_in_session(
                    session,
                    workspace_id=leased.workspace_id,
                    production_run_id=leased.production_run_id,
                    target_status=ProductionRunStatus.FAILED,
                    actor=self._actor,
                    reason=error_msg[:500],
                )

    def run_once(self) -> WorkerExecutionOutcome | None:
        """Authenticate, claim at most one eligible RENDER_SHORT job, execute, and commit."""
        disk_ok, free_gb = self.check_disk_admission()
        if not disk_ok:
            with bind_log_context(worker_id=self._worker_id):
                logger.warning(
                    "worker_disk_admission_blocked",
                    free_disk_gb=free_gb,
                    min_free_disk_gb=self._min_free_disk_gb,
                )
            return None

        with session_scope(self._session_factory) as session:
            self._worker_registry.authenticate_worker_in_session(
                session,
                worker_id=self._worker_id,
                raw_token=self._bearer_token.get_secret_value(),
                allow_statuses={WorkerStatus.ONLINE},
                for_update=True,
            )
            leased = self._job_queue.claim_next_job_in_session(
                session,
                worker_id=self._worker_id,
                lease_seconds=self._lease_seconds,
            )

        if leased is None:
            return None

        return self.execute_leased_job(leased)

    def execute_leased_job(
        self,
        leased: LeasedJob,
        *,
        cancellation_token: CancellationToken | None = None,
    ) -> WorkerExecutionOutcome:
        """Execute an already-leased job with cooperative cancellation, fencing, and cleanup."""
        attempt_dir = safe_resolve_path(
            self._scratch_dir,
            f"job_{leased.job_id.hex}_tok_{leased.fencing_token}",
        )
        token = cancellation_token if cancellation_token is not None else CancellationToken()
        hb_loop = _LeaseHeartbeatLoop(
            job_queue=self._job_queue,
            leased=leased,
            worker_id=self._worker_id,
            lease_seconds=self._lease_seconds,
            interval_seconds=self._heartbeat_interval_seconds,
            cancellation_token=token,
        )
        succeeded = False

        with bind_log_context(
            workspace_id=leased.workspace_id,
            production_run_id=leased.production_run_id,
            job_id=leased.job_id,
            worker_id=self._worker_id,
            fencing_token=leased.fencing_token,
        ):
            try:
                if leased.job_type != RENDER_SHORT_JOB_TYPE:
                    msg = f"Unsupported job_type '{leased.job_type}' for MediaRenderWorker."
                    raise ValidationGateError(msg)

                token.raise_if_cancelled("worker_admission")
                package = self._load_package_for_job(leased)
                destination = leased.payload.get("destination")
                dest_str = str(destination) if isinstance(destination, str) else None

                preflight_plan = self._pipeline._planner.plan(package, destination=dest_str)
                self._pipeline.duration_policy.validate_preflight(
                    preflight_plan, destination=dest_str
                )

                hb_loop.start()
                token.raise_if_cancelled("run_advance")
                self._advance_run_to_rendering(leased)

                result = self._pipeline.produce_package(
                    package=package,
                    production_run_id=leased.production_run_id,
                    work_dir=attempt_dir,
                    prefer_qsv=self._prefer_qsv,
                    destination=dest_str,
                    cancellation_token=token,
                )

                hb_loop.stop()
                if hb_loop.cancelled_event.is_set() or (
                    token.is_cancelled() and not hb_loop.lease_lost_event.is_set()
                ):
                    self._job_queue.finalize_cancellation_after_rollback(leased.job_id)
                    logger.warning("worker_aborted_commit_cancelled")
                    return WorkerExecutionOutcome(
                        job_id=leased.job_id,
                        workspace_id=leased.workspace_id,
                        production_run_id=leased.production_run_id,
                        fencing_token=leased.fencing_token,
                        outcome="CANCELLED",
                        error_message=token.reason,
                    )
                if hb_loop.lease_lost_event.is_set():
                    logger.warning("worker_aborted_commit_lease_lost")
                    return WorkerExecutionOutcome(
                        job_id=leased.job_id,
                        workspace_id=leased.workspace_id,
                        production_run_id=leased.production_run_id,
                        fencing_token=leased.fencing_token,
                        outcome="LEASE_LOST",
                        error_message="Worker lease lost or revoked during render.",
                    )

                try:
                    self._commit_artifacts_and_complete_uow(leased=leased, result=result)
                except SecurityViolationError as exc:
                    if exc.context.get("cancelled") is True:
                        self._job_queue.finalize_cancellation_after_rollback(leased.job_id)
                        return WorkerExecutionOutcome(
                            job_id=leased.job_id,
                            workspace_id=leased.workspace_id,
                            production_run_id=leased.production_run_id,
                            fencing_token=leased.fencing_token,
                            outcome="CANCELLED",
                            error_message=str(exc),
                        )
                    logger.warning("worker_commit_rejected_stale_lease", error=str(exc)[:300])
                    return WorkerExecutionOutcome(
                        job_id=leased.job_id,
                        workspace_id=leased.workspace_id,
                        production_run_id=leased.production_run_id,
                        fencing_token=leased.fencing_token,
                        outcome="LEASE_LOST",
                        error_message=str(exc),
                    )

                succeeded = True
                return WorkerExecutionOutcome(
                    job_id=leased.job_id,
                    workspace_id=leased.workspace_id,
                    production_run_id=leased.production_run_id,
                    fencing_token=leased.fencing_token,
                    outcome="SUCCEEDED",
                    final_video_artifact_id=result.manifest.final_video_artifact_id,
                    final_video_sha256=result.final_video_ref.sha256_hash,
                    manifest_sha256=result.manifest_sha256,
                )

            except ProductionCancelledError as exc:
                hb_loop.stop()
                if hb_loop.lease_lost_event.is_set():
                    logger.warning("worker_aborted_lease_lost", error=str(exc)[:300])
                    return WorkerExecutionOutcome(
                        job_id=leased.job_id,
                        workspace_id=leased.workspace_id,
                        production_run_id=leased.production_run_id,
                        fencing_token=leased.fencing_token,
                        outcome="LEASE_LOST",
                        error_message=str(exc),
                    )
                self._job_queue.finalize_cancellation_after_rollback(leased.job_id)
                logger.warning("worker_aborted_cancelled", error=str(exc)[:300])
                return WorkerExecutionOutcome(
                    job_id=leased.job_id,
                    workspace_id=leased.workspace_id,
                    production_run_id=leased.production_run_id,
                    fencing_token=leased.fencing_token,
                    outcome="CANCELLED",
                    error_message=str(exc),
                )

            except Exception as exc:
                hb_loop.stop()
                retryable = (
                    exc.retryable
                    if isinstance(exc, PlatformError)
                    else not isinstance(
                        exc,
                        (ValidationGateError, SecurityViolationError, BudgetEnforcementError),
                    )
                )
                error_text = f"{type(exc).__name__}: {exc}"
                try:
                    next_status = self._job_queue.fail_job(
                        job_id=leased.job_id,
                        worker_id=self._worker_id,
                        fencing_token=leased.fencing_token,
                        error_message=error_text,
                        retryable=retryable,
                    )
                except SecurityViolationError:
                    return WorkerExecutionOutcome(
                        job_id=leased.job_id,
                        workspace_id=leased.workspace_id,
                        production_run_id=leased.production_run_id,
                        fencing_token=leased.fencing_token,
                        outcome="LEASE_LOST",
                        error_message=error_text,
                    )

                if next_status == JobStatus.CANCELLED:
                    return WorkerExecutionOutcome(
                        job_id=leased.job_id,
                        workspace_id=leased.workspace_id,
                        production_run_id=leased.production_run_id,
                        fencing_token=leased.fencing_token,
                        outcome="CANCELLED",
                        error_message=error_text,
                    )
                if next_status == JobStatus.QUARANTINED_DEAD_LETTER:
                    self._mark_run_failed_best_effort(leased, error_text)
                    return WorkerExecutionOutcome(
                        job_id=leased.job_id,
                        workspace_id=leased.workspace_id,
                        production_run_id=leased.production_run_id,
                        fencing_token=leased.fencing_token,
                        outcome="DEAD_LETTER",
                        error_message=error_text,
                    )
                return WorkerExecutionOutcome(
                    job_id=leased.job_id,
                    workspace_id=leased.workspace_id,
                    production_run_id=leased.production_run_id,
                    fencing_token=leased.fencing_token,
                    outcome="FAILED_RETRYABLE",
                    error_message=error_text,
                )
            finally:
                hb_loop.stop()
                if (succeeded or not self._keep_scratch_on_failure) and attempt_dir.exists():
                    shutil.rmtree(attempt_dir, ignore_errors=True)

    def run_forever(
        self,
        *,
        stop_event: threading.Event,
        poll_interval_seconds: float = 2.0,
        max_jobs: int | None = None,
        max_retained_outcomes: int = DEFAULT_MAX_RETAINED_OUTCOMES,
    ) -> WorkerRunSummary:
        """Poll and execute render jobs with O(1) bounded outcome retention."""
        if max_retained_outcomes < 0:
            msg = f"max_retained_outcomes must be >= 0, got {max_retained_outcomes}."
            raise ValueError(msg)

        recent: deque[WorkerExecutionOutcome] = deque(maxlen=max_retained_outcomes)
        total_processed = 0
        succeeded_count = 0
        failed_retryable_count = 0
        dead_letter_count = 0
        cancelled_count = 0
        lease_lost_count = 0

        while not stop_event.is_set():
            if max_jobs is not None and total_processed >= max_jobs:
                break
            outcome = self.run_once()
            if outcome is not None:
                total_processed += 1
                if outcome.outcome == "SUCCEEDED":
                    succeeded_count += 1
                elif outcome.outcome == "FAILED_RETRYABLE":
                    failed_retryable_count += 1
                elif outcome.outcome == "DEAD_LETTER":
                    dead_letter_count += 1
                elif outcome.outcome == "CANCELLED":
                    cancelled_count += 1
                elif outcome.outcome == "LEASE_LOST":
                    lease_lost_count += 1

                if max_retained_outcomes > 0:
                    recent.append(outcome)

                with bind_log_context(
                    workspace_id=outcome.workspace_id,
                    production_run_id=outcome.production_run_id,
                    job_id=outcome.job_id,
                    worker_id=self._worker_id,
                    fencing_token=outcome.fencing_token,
                ):
                    logger.info(
                        "worker_job_outcome",
                        outcome=outcome.outcome,
                        total_processed=total_processed,
                    )
            else:
                stop_event.wait(timeout=max(0.05, poll_interval_seconds))

        return WorkerRunSummary(
            total_processed=total_processed,
            succeeded_count=succeeded_count,
            failed_retryable_count=failed_retryable_count,
            dead_letter_count=dead_letter_count,
            cancelled_count=cancelled_count,
            lease_lost_count=lease_lost_count,
            recent_outcomes=tuple(recent),
        )
