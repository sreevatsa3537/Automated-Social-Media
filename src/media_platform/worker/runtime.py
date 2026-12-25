"""Single-laptop MediaRenderWorker loop wired to PostgresJobQueue, WorkerRegistry, and Pipeline.

Key reliability & security invariants:
1. Disk admission guard prevents claiming render jobs when free scratch space is below threshold.
2. Serialized authenticated claim executes `WorkerRegistryService.authenticate_worker_in_session`
   (`FOR UPDATE`) and `PostgresJobQueue.claim_next_job_in_session` in the same DB transaction.
3. Background lease heartbeat thread keeps leases alive during FFmpeg renders and propagates
   operator cancellation (`should_cancel=True`) or lease loss cleanly.
4. Atomic Unit-of-Work commit verifies fencing token via `complete_job_in_session`, inserts
   immutable `Artifact` rows (`final_video`, `asset_manifest`, `qa_report`), and advances
   `ProductionRun` to `AWAITING_APPROVAL` inside ONE PostgreSQL transaction.
5. Isolated per-attempt scratch directory is always cleaned up in a `finally:` block.
"""

from __future__ import annotations

import contextlib
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.contracts.production_package import ProductionPackageV1
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.runs import ProductionRunLifecycleService
from media_platform.control.workers import WorkerRegistryService
from media_platform.core.config import safe_resolve_path
from media_platform.core.errors import (
    BudgetEnforcementError,
    PlatformError,
    SecurityViolationError,
    ValidationGateError,
)
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.core import (
    Artifact,
    JobStatus,
    ProductionRun,
    ProductionRunStatus,
    WorkerStatus,
)
from media_platform.db.session import session_scope
from media_platform.ports.queue import LeasedJob
from media_platform.production.pipeline import MediaProductionPipeline
from media_platform.production.schemas import ProductionResult
from media_platform.worker.probe import WorkerHardwareProbe, probe_worker_hardware

logger = get_logger(__name__)

RENDER_SHORT_JOB_TYPE = "RENDER_SHORT"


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


class _LeaseHeartbeatLoop:
    """Background daemon thread extending a job lease and watching for operator cancellation."""

    def __init__(
        self,
        *,
        job_queue: PostgresJobQueue,
        leased: LeasedJob,
        worker_id: uuid.UUID,
        lease_seconds: int,
        interval_seconds: float,
    ) -> None:
        self._job_queue = job_queue
        self._leased = leased
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds
        self._interval = max(1.0, min(interval_seconds, lease_seconds / 3.0))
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
            except SecurityViolationError:
                self.lease_lost_event.set()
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

    def _load_package_for_job(self, leased: LeasedJob) -> ProductionPackageV1:
        raw_pkg: Any = leased.payload.get("production_package")
        if raw_pkg is None:
            with session_scope(self._session_factory) as session:
                run = session.scalar(
                    select(ProductionRun).where(
                        ProductionRun.workspace_id == leased.workspace_id,
                        ProductionRun.id == leased.production_run_id,
                    )
                )
                if run is None:
                    msg = f"ProductionRun {leased.production_run_id} not found."
                    raise ValidationGateError(msg)
                raw_pkg = run.production_package

        if not isinstance(raw_pkg, dict):
            msg = (
                f"Job {leased.job_id} missing valid ProductionPackageV1 in payload or "
                "ProductionRun.production_package."
            )
            raise ValidationGateError(msg)

        try:
            package = ProductionPackageV1.model_validate(raw_pkg)
        except ValidationError as exc:
            msg = f"Invalid ProductionPackageV1 payload for job {leased.job_id}: {exc}"
            raise ValidationGateError(msg) from exc

        if package.workspace_id != leased.workspace_id:
            msg = (
                "Cross-workspace ProductionPackageV1 mismatch: "
                f"package.workspace_id={package.workspace_id} != job.workspace_id={leased.workspace_id}"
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
                msg = (
                    f"Cannot execute RENDER_SHORT for ProductionRun in status '{status.value}'."
                )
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

    def _commit_artifacts_and_complete_uow(
        self,
        *,
        leased: LeasedJob,
        result: ProductionResult,
    ) -> None:
        """Atomically verify fencing token, record Artifact rows, complete job, and advance run."""
        with session_scope(self._session_factory) as session:
            # 1. Verify active lease & fencing token FIRST (Worker FOR SHARE -> Job FOR UPDATE)
            self._job_queue.complete_job_in_session(
                session,
                job_id=leased.job_id,
                worker_id=self._worker_id,
                fencing_token=leased.fencing_token,
            )

            # 2. Persist immutable Artifact rows bound to this workspace & production_run
            common_provenance: dict[str, Any] = {
                "job_id": str(leased.job_id),
                "worker_id": str(self._worker_id),
                "fencing_token": leased.fencing_token,
                "manifest_sha256": result.manifest_sha256,
            }
            session.add_all(
                [
                    Artifact(
                        id=result.manifest.final_video_artifact_id,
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
                        },
                    ),
                    Artifact(
                        id=uuid.uuid4(),
                        workspace_id=leased.workspace_id,
                        production_run_id=leased.production_run_id,
                        artifact_type="asset_manifest",
                        storage_uri=result.manifest_ref.storage_uri,
                        sha256_hash=result.manifest_ref.sha256_hash,
                        byte_size=result.manifest_ref.byte_size,
                        provenance_metadata={
                            **common_provenance,
                            "object_key": result.manifest_ref.object_key,
                        },
                    ),
                    Artifact(
                        id=uuid.uuid4(),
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
                    ),
                ]
            )
            session.flush()

            # 3. Advance ProductionRun atomically RENDERING -> QA_CHECK -> AWAITING_APPROVAL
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
                reason=f"ready for human review (video_sha256={result.final_video_ref.sha256_hash})",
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

    def execute_leased_job(self, leased: LeasedJob) -> WorkerExecutionOutcome:
        """Execute an already-leased job with heartbeat, fencing-safe commit, and scratch cleanup."""
        attempt_dir = safe_resolve_path(
            self._scratch_dir,
            f"job_{leased.job_id.hex}_tok_{leased.fencing_token}",
        )
        hb_loop = _LeaseHeartbeatLoop(
            job_queue=self._job_queue,
            leased=leased,
            worker_id=self._worker_id,
            lease_seconds=self._lease_seconds,
            interval_seconds=self._heartbeat_interval_seconds,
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

                hb_loop.start()
                package = self._load_package_for_job(leased)
                self._advance_run_to_rendering(leased)

                result = self._pipeline.produce_package(
                    package=package,
                    production_run_id=leased.production_run_id,
                    work_dir=attempt_dir,
                    prefer_qsv=self._prefer_qsv,
                )

                hb_loop.stop()
                if hb_loop.cancelled_event.is_set():
                    logger.warning("worker_aborted_commit_cancelled")
                    return WorkerExecutionOutcome(
                        job_id=leased.job_id,
                        workspace_id=leased.workspace_id,
                        production_run_id=leased.production_run_id,
                        fencing_token=leased.fencing_token,
                        outcome="CANCELLED",
                        error_message="Job cancelled by operator during render.",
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
                        with contextlib.suppress(Exception):
                            self._job_queue.fail_job(
                                job_id=leased.job_id,
                                worker_id=self._worker_id,
                                fencing_token=leased.fencing_token,
                                error_message="Aborted commit due to operator cancellation.",
                                retryable=False,
                            )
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
    ) -> list[WorkerExecutionOutcome]:
        """Poll and execute render jobs until `stop_event` is set or `max_jobs` completes."""
        outcomes: list[WorkerExecutionOutcome] = []
        while not stop_event.is_set():
            if max_jobs is not None and len(outcomes) >= max_jobs:
                break
            outcome = self.run_once()
            if outcome is not None:
                outcomes.append(outcome)
            else:
                stop_event.wait(timeout=max(0.1, poll_interval_seconds))
        return outcomes
