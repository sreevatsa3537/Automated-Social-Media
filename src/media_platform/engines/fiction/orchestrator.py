"""Application-level AutonomousFilmOrchestrator coordinating existing platform services.

Architectural invariants:
- Coordinates `FictionEngine`, `StoryBibleRepositoryPort`, `ProductionRunLifecycleService`,
  and `PostgresJobQueue` without replacing any of them.
- NEVER invokes FFmpeg, TTS, visual generation adapters, or publishers directly — delegates
  media execution strictly through `PostgresJobQueue` (`RENDER_SHORT`) to `MediaRenderWorker`.
- NEVER automatically transitions runs to `APPROVED` or `PUBLISHED`; human HMAC approval
  remains mandatory at `AWAITING_APPROVAL`.
- Enforces serialized episode sequencing: episode N+1 cannot start while episode N is still
  in progress, `AWAITING_APPROVAL`, or `FAILED` (must reach `APPROVED` or `PUBLISHED`).
- Provides deterministic idempotency and partial-failure recovery between Story Bible commit,
  `ProductionRun` package persistence, and `RENDER_SHORT` job enqueueing.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Sequence
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.contracts.production_package import (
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
from media_platform.db.models.core import Job, ProductionRun, ProductionRunStatus
from media_platform.db.models.fiction import StoryEpisode, StorySeries
from media_platform.db.session import session_scope
from media_platform.engines.fiction.engine import FictionEngine, compile_production_package
from media_platform.engines.fiction.schemas import EpisodeScriptDraft
from media_platform.engines.fiction.story_bible import StoryBibleRepositoryPort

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
        """Block Episode N until Episode N-1 has reached APPROVED or PUBLISHED."""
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

        if any(
            ProductionRunStatus(r.status) in _PRIOR_EPISODE_APPROVED_STATES for r in prior_runs
        ):
            return

        latest_status = prior_runs[0].status
        msg = (
            f"Cannot start Episode {episode_number}: prerequisite Episode "
            f"{episode_number - 1} is in status '{latest_status}' and must reach "
            "APPROVED or PUBLISHED before advancing the series."
        )
        raise ValidationGateError(
            msg,
            context={
                "series_id": str(series_id),
                "episode_number": episode_number,
                "prerequisite_episode": episode_number - 1,
                "prerequisite_status": latest_status,
            },
        )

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
            recovered_script_json: dict[str, object] | None = None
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

                    # Case A: Package already persisted on ProductionRun -> reuse & ensure job exists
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
                                Job.idempotency_key == render_job_key,
                            )
                        )
                        if existing_job is not None:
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
                            reused_existing_run=True,
                            total_cost_usd=Decimal(str(existing_run.total_cost_usd)),
                        )

                    # Case B: Run exists without package yet (partial failure during/after scripting)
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
                else:
                    # Fresh orchestration: enforce serialized episode sequencing gate first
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

            # Step 2 (outside DB lock): Generate or recover package without double-scripting
            reused_from_story_bible = False
            if recovered_script_json is not None:
                snapshot = self._story_bible_repo.load_snapshot(
                    workspace_id=workspace_id,
                    series_id=series_id,
                    up_to_episode=episode_number - 1,
                )
                draft = EpisodeScriptDraft.model_validate(recovered_script_json)
                package = compile_production_package(snapshot=snapshot, draft=draft)
                pkg_sha = package.canonical_sha256()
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
                reused_existing_run=reused_from_story_bible,
                total_cost_usd=total_cost,
            )
