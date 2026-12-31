"""Application-level AutonomousFilmOrchestrator coordinating existing platform services.

Architectural invariants:
- Coordinates `FictionEngine`, `StoryBibleRepositoryPort`, `ProductionRunLifecycleService`,
  and `PostgresJobQueue` without replacing any of them.
- NEVER invokes FFmpeg, TTS, visual generation adapters, or publishers directly — delegates
  media execution strictly through `PostgresJobQueue` (`RENDER_SHORT`) to `MediaRenderWorker`.
- NEVER automatically transitions runs to `APPROVED` or `PUBLISHED`; human HMAC approval
  remains mandatory at `AWAITING_APPROVAL`.
- Enforces version-matched serialized episode sequencing: episode N+1 cannot start unless the
  latest `ProductionRun` for episode N is `APPROVED` or `PUBLISHED` AND matches the currently
  committed `StoryEpisode.production_package_sha256`.
- Provides exact deterministic package recovery (preserving `ShotPlanBatch` and verifying
  canonical SHA-256 against `StoryEpisode.production_package_sha256`), explicit terminal job
  rejection (`CANCELLED`, `QUARANTINED_DEAD_LETTER`), and zero duplicate runs/jobs.
"""

from __future__ import annotations

import contextlib
import hmac
import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.contracts.production_package import (
    ProductionPackage,
    ProductionPackageV2,
    parse_production_package,
)
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.runs import ProductionRunLifecycleService
from media_platform.core.errors import (
    BudgetEnforcementError,
    SecurityViolationError,
    ValidationGateError,
)
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.core import Job, JobStatus, ProductionRun, ProductionRunStatus
from media_platform.db.models.fiction import StoryEpisode, StorySeries
from media_platform.db.session import session_scope
from media_platform.engines.fiction.engine import FictionEngine, compile_production_package
from media_platform.engines.fiction.story_bible import (
    StoryBibleRepositoryPort,
    extract_committed_package_from_script_json,
    extract_episode_draft_from_script_json,
)

logger = get_logger(__name__)

ORCHESTRATOR_RENDER_JOB_TYPE = "RENDER_SHORT"
_ORCHESTRATOR_RUN_NAMESPACE = uuid.UUID("7f3b9c80-5f9b-4f88-9b70-3b2a9d1c4e10")
_ZERO_USD = Decimal("0.000000")
_PRIOR_EPISODE_APPROVED_STATES = frozenset(
    {
        ProductionRunStatus.APPROVED,
        ProductionRunStatus.PUBLISHED,
    }
)
_REUSABLE_JOB_STATES = frozenset(
    {
        JobStatus.PENDING,
        JobStatus.LEASED,
        JobStatus.RUNNING,
        JobStatus.FAILED_RETRYABLE,
        JobStatus.SUCCEEDED,
    }
)
_TERMINAL_FAILED_JOB_STATES = frozenset(
    {
        JobStatus.CANCELLED,
        JobStatus.QUARANTINED_DEAD_LETTER,
    }
)


def derive_orchestration_run_id(
    *,
    workspace_id: uuid.UUID,
    idempotency_key: str,
) -> uuid.UUID:
    """Derive a stable, tenant-scoped UUIDv5 ProductionRun ID from `(workspace_id, key)`."""
    clean_key = idempotency_key.strip()
    if not clean_key or len(clean_key) > 128:
        msg = "idempotency_key must be 1..128 non-whitespace characters."
        raise ValidationGateError(msg)
    return uuid.uuid5(_ORCHESTRATOR_RUN_NAMESPACE, f"{workspace_id}:{clean_key}")


def _derive_render_job_idempotency_key(
    *,
    production_run_id: uuid.UUID,
    idempotency_key: str,
) -> str:
    candidate = f"render:{idempotency_key.strip()}"
    if len(candidate) <= 128:
        return candidate
    return f"render:{production_run_id.hex}"


def _extract_run_package_sha256(run: ProductionRun) -> str | None:
    if not isinstance(run.production_package, dict) or not run.production_package:
        return None
    try:
        parsed = parse_production_package(run.production_package)
    except Exception:
        return None
    return parsed.canonical_sha256()


class EpisodeOrchestrationResult(BaseModel):
    """Typed orchestration result returned by `AutonomousFilmOrchestrator.start_episode_production`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: uuid.UUID
    channel_id: uuid.UUID
    series_id: uuid.UUID
    episode_id: uuid.UUID
    episode_number: int = Field(ge=1)
    production_run_id: uuid.UUID
    render_job_id: uuid.UUID
    production_package_sha256: str = Field(min_length=64, max_length=64)
    run_status: ProductionRunStatus
    render_job_status: JobStatus | None = None
    reused_existing_run: bool = False
    total_cost_usd: Decimal = Field(default=_ZERO_USD, ge=_ZERO_USD)


class AutonomousFilmOrchestrator:
    """Coordinates Story Bible, FictionEngine, ProductionRun lifecycle, and PostgreSQL job queue."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        fiction_engine: FictionEngine,
        run_lifecycle: ProductionRunLifecycleService,
        job_queue: PostgresJobQueue,
        story_bible_repo: StoryBibleRepositoryPort,
    ) -> None:
        self._session_factory = session_factory
        self._fiction_engine = fiction_engine
        self._run_lifecycle = run_lifecycle
        self._job_queue = job_queue
        self._story_bible_repo = story_bible_repo

    def _validate_prior_episode_approved_in_session(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
        series_id: uuid.UUID,
        episode_number: int,
    ) -> None:
        """Block Episode N until Episode N-1's current committed version is APPROVED/PUBLISHED."""
        if episode_number <= 1:
            return

        prev_ep = session.scalar(
            select(StoryEpisode).where(
                StoryEpisode.workspace_id == workspace_id,
                StoryEpisode.series_id == series_id,
                StoryEpisode.episode_number == episode_number - 1,
            )
        )
        if prev_ep is None:
            msg = (
                f"Cannot start Episode {episode_number}: prerequisite Episode "
                f"{episode_number - 1} does not exist in series {series_id}."
            )
            raise ValidationGateError(msg)

        committed_sha = (prev_ep.production_package_sha256 or "").strip().lower()
        if len(committed_sha) != 64:
            msg = (
                f"Cannot start Episode {episode_number}: prerequisite Episode "
                f"{episode_number - 1} has no committed production_package_sha256."
            )
            raise ValidationGateError(msg)

        prior_runs = list(
            session.scalars(
                select(ProductionRun)
                .where(
                    ProductionRun.workspace_id == workspace_id,
                    ProductionRun.channel_id == channel_id,
                    ProductionRun.episode_id == prev_ep.id,
                )
                .order_by(ProductionRun.created_at.desc())
            )
        )
        if not prior_runs:
            msg = (
                f"Cannot start Episode {episode_number}: prerequisite Episode "
                f"{episode_number - 1} has no ProductionRun yet."
            )
            raise ValidationGateError(msg)

        # Latest run must itself be APPROVED/PUBLISHED AND match the committed StoryEpisode hash
        latest_run = prior_runs[0]
        latest_status = ProductionRunStatus(latest_run.status)
        latest_sha = _extract_run_package_sha256(latest_run)

        if latest_status not in _PRIOR_EPISODE_APPROVED_STATES:
            msg = (
                f"Cannot start Episode {episode_number}: prerequisite Episode "
                f"{episode_number - 1} latest run is in status '{latest_status.value}' and must "
                "reach APPROVED or PUBLISHED before advancing the series."
            )
            raise ValidationGateError(
                msg,
                context={
                    "series_id": str(series_id),
                    "episode_number": episode_number,
                    "prerequisite_episode": episode_number - 1,
                    "prerequisite_status": latest_status.value,
                    "expected_package_sha256": committed_sha,
                    "latest_run_package_sha256": latest_sha,
                },
            )

        if latest_sha is None or not hmac.compare_digest(latest_sha, committed_sha):
            msg = (
                f"Cannot start Episode {episode_number}: prerequisite Episode "
                f"{episode_number - 1} approved ProductionRun package hash does not match the "
                "currently committed StoryEpisode version."
            )
            raise ValidationGateError(
                msg,
                context={
                    "series_id": str(series_id),
                    "episode_number": episode_number,
                    "prerequisite_episode": episode_number - 1,
                    "expected_package_sha256": committed_sha,
                    "approved_run_package_sha256": latest_sha,
                },
            )

    def _validate_existing_render_job(
        self,
        *,
        existing_job: Job,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        expected_package_sha256: str,
    ) -> JobStatus:
        """Verify job ownership, run/package binding, and reject terminal cancelled/dead-letter."""
        if (
            existing_job.workspace_id != workspace_id
            or existing_job.production_run_id != production_run_id
            or existing_job.job_type != ORCHESTRATOR_RENDER_JOB_TYPE
        ):
            msg = (
                f"Existing job {existing_job.id} ownership/binding mismatch for "
                f"ProductionRun {production_run_id}."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "job_id": str(existing_job.id),
                    "expected_run_id": str(production_run_id),
                    "actual_run_id": str(existing_job.production_run_id),
                    "job_type": existing_job.job_type,
                },
            )

        job_pkg_sha = (
            str(existing_job.payload.get("production_package_sha256") or "").strip().lower()
            if isinstance(existing_job.payload, dict)
            else ""
        )
        if not job_pkg_sha or not hmac.compare_digest(job_pkg_sha, expected_package_sha256.lower()):
            msg = (
                f"Existing render job {existing_job.id} payload package digest disagrees with "
                f"ProductionRun {production_run_id} package digest."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "job_id": str(existing_job.id),
                    "expected_package_sha256": expected_package_sha256.lower(),
                    "job_package_sha256": job_pkg_sha,
                },
            )

        job_status = JobStatus(existing_job.status)
        if job_status in _TERMINAL_FAILED_JOB_STATES:
            msg = (
                f"Existing render job {existing_job.id} for ProductionRun {production_run_id} "
                f"is in terminal status '{job_status.value}' and cannot be returned as active "
                "work; inspect the failure or start a new run with a fresh idempotency_key."
            )
            raise ValidationGateError(
                msg,
                context={
                    "job_id": str(existing_job.id),
                    "job_status": job_status.value,
                    "production_run_id": str(production_run_id),
                },
            )
        if job_status not in _REUSABLE_JOB_STATES:
            msg = f"Unsupported job status '{job_status.value}' on job {existing_job.id}."
            raise ValidationGateError(msg)
        return job_status

    def _recover_committed_package(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        episode_number: int,
        recovered_script_json: dict[str, Any],
        expected_committed_sha: str | None,
    ) -> tuple[ProductionPackage, str]:
        """Recover the exact committed package and verify canonical SHA-256 fail-closed."""
        expected_norm = (expected_committed_sha or "").strip().lower()
        committed_pkg = extract_committed_package_from_script_json(recovered_script_json)

        if committed_pkg is not None:
            actual_sha = committed_pkg.canonical_sha256()
            if expected_norm and not hmac.compare_digest(actual_sha, expected_norm):
                msg = (
                    f"Recovered committed package for Episode {episode_number} has SHA-256 "
                    f"{actual_sha[:12]}, which disagrees with StoryEpisode committed hash "
                    f"{expected_norm[:12]}."
                )
                raise ValidationGateError(
                    msg,
                    context={
                        "episode_number": episode_number,
                        "recovered_sha256": actual_sha,
                        "expected_sha256": expected_norm,
                    },
                )
            return committed_pkg, actual_sha

        # Historical/legacy script_json without embedded package: recompile ONLY if hash matches
        draft = extract_episode_draft_from_script_json(recovered_script_json)
        if draft is None:
            msg = (
                f"Cannot recover Episode {episode_number}: persisted StoryEpisode.script_json "
                "is neither a valid committed package nor a valid EpisodeScriptDraft."
            )
            raise ValidationGateError(msg)

        snapshot = self._story_bible_repo.load_snapshot(
            workspace_id=workspace_id,
            series_id=series_id,
            up_to_episode=episode_number - 1,
        )
        recompiled = compile_production_package(snapshot=snapshot, draft=draft)
        recompiled_sha = recompiled.canonical_sha256()
        if expected_norm and not hmac.compare_digest(recompiled_sha, expected_norm):
            msg = (
                f"Exact package recovery failed for Episode {episode_number}: recompiled package "
                f"SHA-256 ({recompiled_sha[:12]}) does not match committed StoryEpisode hash "
                f"({expected_norm[:12]}), refusing to silently substitute a different package."
            )
            raise ValidationGateError(
                msg,
                context={
                    "episode_number": episode_number,
                    "recompiled_sha256": recompiled_sha,
                    "expected_sha256": expected_norm,
                },
            )
        return recompiled, recompiled_sha

    def _mark_run_failed_best_effort(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID,
        target_status: ProductionRunStatus,
        actor: str,
        reason: str,
    ) -> None:
        with contextlib.suppress(Exception), session_scope(self._session_factory) as session:
            run = session.scalar(
                select(ProductionRun).where(
                    ProductionRun.workspace_id == workspace_id,
                    ProductionRun.id == production_run_id,
                )
            )
            if run is not None and ProductionRunStatus(run.status) not in {
                ProductionRunStatus.APPROVED,
                ProductionRunStatus.PUBLISHED,
                target_status,
            }:
                self._run_lifecycle.transition_run_in_session(
                    session,
                    workspace_id=workspace_id,
                    production_run_id=production_run_id,
                    target_status=target_status,
                    actor=actor,
                    reason=reason[:500],
                )

    def start_episode_production(
        self,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
        series_id: uuid.UUID,
        episode_number: int,
        profile_name: str = "gemini_free",
        idempotency_key: str,
        target_duration_sec: int | None = None,
        enable_llm_critic: bool = False,
        use_cache: bool = True,
        required_capabilities: Sequence[str] = (),
        max_attempts: int = 3,
        actor: str = "autonomous_orchestrator",
    ) -> EpisodeOrchestrationResult:
        """Orchestrate episode scripting, package binding, and render job enqueueing safely.

        Always stops prior to human approval (worker transitions completed renders to
        `AWAITING_APPROVAL`; never auto-approves or auto-publishes).
        """
        if episode_number < 1:
            msg = f"episode_number must be >= 1, got {episode_number}."
            raise ValidationGateError(msg)

        clean_key = idempotency_key.strip()
        run_id = derive_orchestration_run_id(
            workspace_id=workspace_id,
            idempotency_key=clean_key,
        )
        render_job_key = _derive_render_job_idempotency_key(
            production_run_id=run_id,
            idempotency_key=clean_key,
        )

        with bind_log_context(workspace_id=workspace_id, production_run_id=run_id):
            # Transaction 1: Validate ownership, episode sequencing, and resolve/create run
            recovered_script_json: dict[str, Any] | None = None
            expected_committed_sha: str | None = None
            with session_scope(self._session_factory) as session:
                series = session.scalar(
                    select(StorySeries)
                    .where(
                        StorySeries.workspace_id == workspace_id,
                        StorySeries.id == series_id,
                    )
                    .with_for_update()
                )
                if series is None:
                    msg = f"StorySeries {series_id} not found in workspace {workspace_id}."
                    raise LookupError(msg)
                if series.channel_id != channel_id:
                    msg = (
                        f"Series {series_id} belongs to channel {series.channel_id}, "
                        f"not requested channel {channel_id}."
                    )
                    raise SecurityViolationError(msg)
                if episode_number > series.total_planned_episodes:
                    msg = (
                        f"Requested episode_number={episode_number} exceeds series "
                        f"total_planned_episodes={series.total_planned_episodes}."
                    )
                    raise ValidationGateError(msg)

                episode_row = session.scalar(
                    select(StoryEpisode).where(
                        StoryEpisode.workspace_id == workspace_id,
                        StoryEpisode.series_id == series_id,
                        StoryEpisode.episode_number == episode_number,
                    )
                )
                if episode_row is None:
                    msg = (
                        f"StoryEpisode {episode_number} not found for series {series_id} "
                        f"in workspace {workspace_id}."
                    )
                    raise LookupError(msg)
                episode_id = episode_row.id

                existing_run = session.scalar(
                    select(ProductionRun)
                    .where(
                        ProductionRun.workspace_id == workspace_id,
                        ProductionRun.id == run_id,
                    )
                    .with_for_update()
                )

                if existing_run is not None:
                    if (
                        existing_run.channel_id != channel_id
                        or existing_run.episode_id != episode_id
                    ):
                        msg = (
                            f"Conflicting idempotency_key '{clean_key}': existing ProductionRun "
                            f"{run_id} is bound to channel={existing_run.channel_id}, "
                            f"episode_id={existing_run.episode_id}."
                        )
                        raise ValidationGateError(msg)

                    # Case A: Package already persisted on ProductionRun -> validate job & return
                    if isinstance(existing_run.production_package, dict):
                        parsed_pkg = parse_production_package(existing_run.production_package)
                        if (
                            target_duration_sec is not None
                            and isinstance(parsed_pkg, ProductionPackageV2)
                            and parsed_pkg.target_duration_sec != target_duration_sec
                        ):
                            msg = (
                                f"Conflicting idempotency_key '{clean_key}': existing package "
                                f"target_duration_sec={parsed_pkg.target_duration_sec} != "
                                f"requested {target_duration_sec}."
                            )
                            raise ValidationGateError(msg)

                        pkg_sha = parsed_pkg.canonical_sha256()
                        job_payload = {
                            "production_package_sha256": pkg_sha,
                            "series_id": str(series_id),
                            "episode_number": episode_number,
                        }
                        existing_job = session.scalar(
                            select(Job).where(
                                Job.workspace_id == workspace_id,
                                Job.job_type == ORCHESTRATOR_RENDER_JOB_TYPE,
                                Job.idempotency_key == render_job_key,
                            )
                        )
                        if existing_job is not None:
                            job_status = self._validate_existing_render_job(
                                existing_job=existing_job,
                                workspace_id=workspace_id,
                                production_run_id=run_id,
                                expected_package_sha256=pkg_sha,
                            )
                            job_id = existing_job.id
                        else:
                            # Partial-failure recovery: package saved, job not yet enqueued
                            cur_status = ProductionRunStatus(existing_run.status)
                            if cur_status == ProductionRunStatus.SCRIPTING:
                                self._run_lifecycle.transition_run_in_session(
                                    session,
                                    workspace_id=workspace_id,
                                    production_run_id=run_id,
                                    target_status=ProductionRunStatus.PRODUCING_ASSETS,
                                    actor=actor,
                                    reason="recovered render job enqueue after partial failure",
                                )
                            job_id = self._job_queue.enqueue_job_in_session(
                                session,
                                workspace_id=workspace_id,
                                production_run_id=run_id,
                                job_type=ORCHESTRATOR_RENDER_JOB_TYPE,
                                idempotency_key=render_job_key,
                                payload=job_payload,
                                required_capabilities=required_capabilities,
                                max_attempts=max_attempts,
                            )
                            job_status = JobStatus.PENDING

                        return EpisodeOrchestrationResult(
                            workspace_id=workspace_id,
                            channel_id=channel_id,
                            series_id=series_id,
                            episode_id=episode_id,
                            episode_number=episode_number,
                            production_run_id=run_id,
                            render_job_id=job_id,
                            production_package_sha256=pkg_sha,
                            run_status=ProductionRunStatus(existing_run.status),
                            render_job_status=job_status,
                            reused_existing_run=True,
                            total_cost_usd=Decimal(str(existing_run.total_cost_usd)),
                        )

                    # Case B: Run exists without package yet (crash during/after scripting)
                    cur_status = ProductionRunStatus(existing_run.status)
                    if cur_status in {
                        ProductionRunStatus.CREATED,
                        ProductionRunStatus.FAILED,
                        ProductionRunStatus.PAUSED_BUDGET_LIMIT,
                    }:
                        self._run_lifecycle.transition_run_in_session(
                            session,
                            workspace_id=workspace_id,
                            production_run_id=run_id,
                            target_status=ProductionRunStatus.SCRIPTING,
                            actor=actor,
                            reason="resuming episode orchestration after partial failure",
                        )
                    elif cur_status != ProductionRunStatus.SCRIPTING:
                        msg = (
                            f"Existing ProductionRun {run_id} is in status '{cur_status.value}' "
                            "without a persisted production_package."
                        )
                        raise ValidationGateError(msg)

                    if isinstance(episode_row.script_json, dict) and episode_row.script_json:
                        recovered_script_json = dict(episode_row.script_json)
                        expected_committed_sha = episode_row.production_package_sha256
                else:
                    # Fresh orchestration: enforce version-matched episode sequencing gate first
                    self._validate_prior_episode_approved_in_session(
                        session,
                        workspace_id=workspace_id,
                        channel_id=channel_id,
                        series_id=series_id,
                        episode_number=episode_number,
                    )
                    self._run_lifecycle.create_run_in_session(
                        session,
                        workspace_id=workspace_id,
                        channel_id=channel_id,
                        engine_type="FICTION",
                        actor=actor,
                        episode_id=episode_id,
                        package_schema_version="2.0",
                        production_run_id=run_id,
                    )
                    self._run_lifecycle.transition_run_in_session(
                        session,
                        workspace_id=workspace_id,
                        production_run_id=run_id,
                        target_status=ProductionRunStatus.SCRIPTING,
                        actor=actor,
                        reason=f"starting episode {episode_number} orchestration",
                    )

            # Step 2 (outside DB lock): Recover exact committed package OR generate fresh
            reused_from_story_bible = False
            if recovered_script_json is not None:
                package, pkg_sha = self._recover_committed_package(
                    workspace_id=workspace_id,
                    series_id=series_id,
                    episode_number=episode_number,
                    recovered_script_json=recovered_script_json,
                    expected_committed_sha=expected_committed_sha,
                )
                total_cost = _ZERO_USD
                reused_from_story_bible = True
            else:
                try:
                    ep_res = self._fiction_engine.generate_episode_package(
                        workspace_id=workspace_id,
                        series_id=series_id,
                        episode_number=episode_number,
                        production_run_id=run_id,
                        profile_name=profile_name,
                        target_duration_sec=target_duration_sec,
                        enable_llm_critic=enable_llm_critic,
                        use_cache=use_cache,
                    )
                except BudgetEnforcementError as exc:
                    self._mark_run_failed_best_effort(
                        workspace_id=workspace_id,
                        production_run_id=run_id,
                        target_status=ProductionRunStatus.PAUSED_BUDGET_LIMIT,
                        actor=actor,
                        reason=f"BudgetEnforcementError: {exc}",
                    )
                    raise
                except Exception as exc:
                    self._mark_run_failed_best_effort(
                        workspace_id=workspace_id,
                        production_run_id=run_id,
                        target_status=ProductionRunStatus.FAILED,
                        actor=actor,
                        reason=f"{type(exc).__name__}: {exc}",
                    )
                    raise
                package = ep_res.production_package
                pkg_sha = ep_res.production_package_sha256
                total_cost = ep_res.total_cost_usd

            # Transaction 2: Atomically bind immutable package to ProductionRun & enqueue RENDER_SHORT
            pkg_dict = package.model_dump(mode="json")
            with session_scope(self._session_factory) as session:
                run_row = session.scalar(
                    select(ProductionRun)
                    .where(
                        ProductionRun.workspace_id == workspace_id,
                        ProductionRun.id == run_id,
                    )
                    .with_for_update()
                )
                if run_row is None:
                    msg = f"ProductionRun {run_id} vanished before package persistence."
                    raise LookupError(msg)
                run_row.package_schema_version = package.schema_version

                snap = self._run_lifecycle.transition_run_in_session(
                    session,
                    workspace_id=workspace_id,
                    production_run_id=run_id,
                    target_status=ProductionRunStatus.PRODUCING_ASSETS,
                    actor=actor,
                    reason=(
                        f"episode {episode_number} package persisted "
                        f"(sha256={pkg_sha[:12]})"
                    ),
                    production_package=pkg_dict,
                )
                job_id = self._job_queue.enqueue_job_in_session(
                    session,
                    workspace_id=workspace_id,
                    production_run_id=run_id,
                    job_type=ORCHESTRATOR_RENDER_JOB_TYPE,
                    idempotency_key=render_job_key,
                    payload={
                        "production_package_sha256": pkg_sha,
                        "series_id": str(series_id),
                        "episode_number": episode_number,
                    },
                    required_capabilities=required_capabilities,
                    max_attempts=max_attempts,
                )

            logger.info(
                "autonomous_episode_orchestration_enqueued",
                series_id=str(series_id),
                episode_number=episode_number,
                render_job_id=str(job_id),
                package_sha256=pkg_sha,
                reused_from_story_bible=reused_from_story_bible,
            )
            return EpisodeOrchestrationResult(
                workspace_id=workspace_id,
                channel_id=channel_id,
                series_id=series_id,
                episode_id=episode_id,
                episode_number=episode_number,
                production_run_id=run_id,
                render_job_id=job_id,
                production_package_sha256=pkg_sha,
                run_status=snap.status,
                render_job_status=JobStatus.PENDING,
                reused_existing_run=reused_from_story_bible,
                total_cost_usd=total_cost,
            )
