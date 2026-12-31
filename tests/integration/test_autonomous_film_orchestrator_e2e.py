"""Full PostgreSQL 16 + S3/LocalStorage + FFmpeg E2E acceptance suite for Commit 4B.2."""

from __future__ import annotations

import json
import os
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.adapters.llm import StructuredLLMService
from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts import (
    ShotPlan,
    ShotVisualQAResult,
    VisualContinuitySpec,
    VisualQACheckResult,
)
from media_platform.control.approvals import ApprovalService, PublishBundle
from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.control.checkpoints import PostgresProductionCheckpointStore
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.runs import ProductionRunLifecycleService
from media_platform.control.visual_references import PostgresVisualReferenceResolver
from media_platform.control.workers import WorkerRegistryService
from media_platform.core.errors import ValidationGateError
from media_platform.db.models.core import (
    ApprovalDecision,
    ApprovalRecord,
    Channel,
    Job,
    ProductionRun,
    ProductionRunStatus,
    Workspace,
)
from media_platform.db.models.fiction import CharacterRole, EpistemicState, FactCategory
from media_platform.db.session import session_scope
from media_platform.engines.fiction import (
    AutonomousFilmOrchestrator,
    CharacterKnowledgeEntry,
    CharacterProfile,
    EpisodeOutline,
    EpisodeScriptDraft,
    FictionEngine,
    PostgresStoryBibleRepository,
    PropRecord,
    PropStateChange,
    ScriptBeat,
    SeasonArcPlan,
    StoryFactSpec,
    derive_orchestration_run_id,
)
from media_platform.ports.llm import (
    LLMRequest,
    LLMResponse,
    LLMUsage,
    ModelProfile,
    ModelProfileRegistry,
)
from media_platform.ports.media import SceneVisualResult
from media_platform.production import FILM_DURATION_POLICY, MediaProductionPipeline
from media_platform.worker import MediaRenderWorker

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with PostgreSQL 16 and FFmpeg running to execute.",
    ),
]

_TEST_SIGNING_KEY = "orchestrator-e2e-approval-signing-key-32chars"


class _QueueMockLLMProvider:
    """Deterministic zero-network LLM provider serving pre-built JSON responses in order."""

    provider_name = "gemini"

    def __init__(self, payloads: list[str]) -> None:
        self._payloads = list(payloads)
        self.calls = 0

    def generate(self, request: LLMRequest) -> LLMResponse:
        _ = request
        idx = min(self.calls, len(self._payloads) - 1)
        self.calls += 1
        return LLMResponse(
            raw_text=self._payloads[idx],
            provider="gemini",
            model_name="gemini-2.5-flash",
            usage=LLMUsage(input_tokens=100, output_tokens=120, latency_ms=5),
        )


class _FakeVisualQAReviewer:
    profile_name = "gemini_free"

    def review_shot_visual(
        self,
        *,
        visual: SceneVisualResult,
        shot_plan: ShotPlan,
        narration_text: str,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        continuity_summary: str = "",
        cancellation_check: Any | None = None,
    ) -> ShotVisualQAResult:
        _ = (narration_text, workspace_id, production_run_id, continuity_summary, cancellation_check)
        return ShotVisualQAResult(
            scene_index=visual.scene_index,
            shot_id=shot_plan.shot_id,
            shot_plan_sha256=shot_plan.canonical_sha256(),
            visual_sha256=visual.sha256_hash,
            reviewer_provider="gemini",
            model_id="gemini-2.5-flash",
            status="PASS",
            confidence=0.95,
            checks=(
                VisualQACheckResult(
                    check_id="required_visible_evidence",
                    expected_condition="Visible",
                    observed_visual_evidence="Visible",
                    status="PASS",
                    confidence=0.95,
                    explanation="Verified by fake reviewer",
                ),
            ),
            summary="PASS",
            human_review_required=True,
        )


def _make_arc() -> SeasonArcPlan:
    return SeasonArcPlan(
        series_slug="orch-cellar",
        series_title="Orchestrated Cellar",
        premise="An engineer traces a ringing rotary telephone across two connected episodes.",
        tone_guide="Grounded claustrophobic nocturnal thriller.",
        characters=(
            CharacterProfile(
                name="Maya",
                role=CharacterRole.PROTAGONIST,
                voice_id="kokoro_af_heart",
                visual_signature="Woman in damp charcoal raincoat",
                introduced_episode_num=1,
            ),
        ),
        initial_facts=(
            StoryFactSpec(
                fact_key="cellar_line_cut",
                summary="The basement telephone line was disconnected years ago.",
                category=FactCategory.CLUE,
                introduced_episode_num=1,
            ),
        ),
        initial_knowledge=(
            CharacterKnowledgeEntry(
                character_name="Maya",
                fact_key="cellar_line_cut",
                epistemic_state=EpistemicState.KNOWS,
                learned_in_episode_num=0,
            ),
        ),
        episodes=(
            EpisodeOutline(
                episode_number=1,
                title="Ep 1: The Ring",
                synopsis="Maya answers the ringing basement phone and spots a red cord tag.",
                hook_premise="The cut phone rings at 2:14 AM.",
                cliffhanger_hook="The handset hums with sixty-hertz static.",
                featured_characters=("Maya",),
                target_duration_sec=60,
            ),
            EpisodeOutline(
                episode_number=2,
                title="Ep 2: The Tag",
                synopsis="Maya pays off the red cord tag using the lifted handset.",
                hook_premise="The lifted handset still hums.",
                cliffhanger_hook="Footsteps stop above the locked door.",
                featured_characters=("Maya",),
                target_duration_sec=60,
            ),
        ),
        visual_continuity=VisualContinuitySpec(
            primary_location_id="cellar_room",
            primary_location_description="Windowless poured-concrete basement cellar",
            environment_type="interior",
            time_of_day="night",
            lighting_palette="deep charcoal shadows, cold LED flashlight beam",
            color_grade="desaturated 35mm noir",
            cinematic_style_anchor="claustrophobic thriller",
        ),
        max_film_duration_sec=300,
    )


def _ep1_json() -> str:
    draft = EpisodeScriptDraft(
        episode_number=1,
        title="Ep 1: The Ring",
        hook_line="The disconnected basement rotary phone rang once beneath the wooden stairs.",
        protagonist_goal="Trace who spliced the basement telephone line.",
        personal_stakes="The cellar exit door is bolted shut and her inhaler is upstairs.",
        target_duration_sec=60,
        initial_props=(
            PropRecord(
                prop_id="rotary_telephone",
                description="dusty black rotary telephone",
                location_id="cellar_room",
                state="intact on floor",
                holder=None,
            ),
        ),
        beats=(
            ScriptBeat(
                scene_index=0,
                narration_text=(
                    "At two fourteen AM, Maya stepped into the locked concrete cellar and "
                    "spotted the dusty black rotary telephone ringing beneath the wooden steps "
                    "with a faded red tag tied around the frayed cord beside the damp floor."
                ),
                visual_prompt="Dusty black rotary telephone beneath cellar stairs in flashlight",
                characters_present=("Maya",),
                narrative_function="hook_anomaly",
                protagonist_objective="Find why the disconnected line is ringing",
                action="Maya kneels beside the stairs and inspects the frayed cord",
                information_revealed="A faded red tag marks the spliced cord",
                consequence="Maya reaches for the ringing rotary handset",
                location_id="cellar_room",
                environment_type="interior",
                time_of_day="night",
                clue_setup_keys=("red_cord_tag",),
            ),
            ScriptBeat(
                scene_index=1,
                narration_text=(
                    "Lifting the cold handset off the cradle, Maya heard the sixty-hertz hum "
                    "of the basement breaker box echoing live across the wet concrete walls "
                    "as she carried the phone into the dark corner near the metal shelving."
                ),
                visual_prompt="Maya holding black rotary handset in concrete basement corner",
                characters_present=("Maya",),
                narrative_function="discovery",
                action="Maya lifts the rotary handset and moves to the cellar corner",
                information_revealed="The call originates from inside the same basement",
                cause_from_previous_beat="Spotting the spliced cord prompted Maya to answer",
                consequence="Maya inspects the breaker panel behind the shelving",
                location_id="cellar_room",
                environment_type="interior",
                time_of_day="night",
                prop_changes=(
                    PropStateChange(
                        prop_id="rotary_telephone",
                        new_state="handset lifted",
                        new_holder="Maya",
                        reason="Maya lifted the rotary telephone handset to listen",
                    ),
                ),
            ),
            ScriptBeat(
                scene_index=2,
                narration_text=(
                    "Aiming her flashlight past the rusted shelves, Maya saw fresh brass "
                    "filings glittering beneath the bolted iron latch while the open handset "
                    "kept counting upward in the silent dark cellar room beside her boots."
                ),
                visual_prompt="Flashlight beam across brass filings beneath bolted cellar latch",
                characters_present=("Maya",),
                narrative_function="consequence",
                action="Maya checks the cellar door latch and sees fresh brass filings",
                information_revealed="Someone cut a duplicate brass padlock key tonight",
                cause_from_previous_beat="Hearing the live breaker hum drove her to check exits",
                consequence="Maya prepares to trace the red cord tag upstairs",
                location_id="cellar_room",
                environment_type="interior",
                time_of_day="night",
            ),
        ),
        publish_title="The Disconnected Phone Rang Inside My Cellar (Ep 1)",
    )
    return json.dumps(draft.model_dump(mode="json"))


def _ep2_json() -> str:
    draft = EpisodeScriptDraft(
        episode_number=2,
        title="Ep 2: The Tag",
        hook_line="The lifted rotary handset still hummed with sixty-hertz basement static.",
        protagonist_goal="Identify which upstairs apartment shares the spliced line.",
        personal_stakes="The accomplice upstairs still holds the outer padlock key.",
        target_duration_sec=60,
        beats=(
            ScriptBeat(
                scene_index=0,
                narration_text=(
                    "Holding the lifted rotary telephone beside the wet concrete wall, Maya "
                    "traced the spliced cord upward into a concealed metal junction box "
                    "mounted tightly above the rusted copper cellar water pipe in darkness."
                ),
                visual_prompt="Maya holding rotary handset tracing cord to cellar junction box",
                characters_present=("Maya",),
                narrative_function="setup",
                protagonist_objective="Trace the spliced cord to its paired extension",
                action="Maya follows the frayed cord to the ceiling junction box",
                information_revealed="The spliced cord connects directly to an upstairs line",
                consequence="Maya spins the rotary dial to trigger the paired buzzer",
                location_id="cellar_room",
                environment_type="interior",
                time_of_day="night",
            ),
            ScriptBeat(
                scene_index=1,
                narration_text=(
                    "Spinning the brass dial once sent a muffled chime echoing through the "
                    "concrete joists directly overhead while fine plaster dust drifted down "
                    "onto her damp charcoal raincoat inside the narrow cold flashlight beam."
                ),
                visual_prompt="Close-up of Maya spinning rotary dial in dim concrete cellar",
                characters_present=("Maya",),
                narrative_function="discovery",
                action="Maya dials the rotary telephone and listens to the chime overhead",
                information_revealed="An extension chimes directly above the cellar door",
                cause_from_previous_beat="Finding the junction box led Maya to test the dial",
                consequence="Maya compares the red cord tag to the stamped conduit numbers",
                location_id="cellar_room",
                environment_type="interior",
                time_of_day="night",
                prop_changes=(
                    PropStateChange(
                        prop_id="rotary_telephone",
                        new_state="dialed redial",
                        reason="Maya dialed the rotary telephone to trigger the upstairs chime",
                    ),
                ),
            ),
            ScriptBeat(
                scene_index=2,
                narration_text=(
                    "Matching the faded red cord tag from Episode 1 against the stamped brass "
                    "conduit proved the spliced line belonged to apartment three B as heavy "
                    "footsteps paused right above the locked iron cellar exit door."
                ),
                visual_prompt="Flashlight beam on faded red tag beside stamped 3B conduit",
                characters_present=("Maya",),
                narrative_function="reversal",
                action="Maya holds the Episode 1 red cord tag next to conduit 3B",
                information_revealed="Apartment 3B controls the spliced basement telephone",
                cause_from_previous_beat="Hearing the overhead chime drove Maya to match the tag",
                consequence="Maya braces as footsteps pause directly outside the exit",
                location_id="cellar_room",
                environment_type="interior",
                time_of_day="night",
                clue_payoff_keys=("red_cord_tag",),
            ),
        ),
        publish_title="The Red Cord Tag Matched Apartment 3B (Ep 2)",
    )
    return json.dumps(draft.model_dump(mode="json"))


def test_autonomous_film_orchestrator_full_e2e_idempotency_sequencing_and_approval_gate(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"orch-ws-{ws_id.hex[:8]}", name="Orch WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    registry = ModelProfileRegistry(
        profiles={
            "gemini_free": ModelProfile(
                profile_name="gemini_free",
                provider="gemini",
                model_name="gemini-2.5-flash",
                is_paid_tier=False,
                fallback_profiles=(),
            )
        }
    )
    mock_llm = _QueueMockLLMProvider([_ep1_json(), _ep2_json()])
    llm_svc = StructuredLLMService(
        providers={"gemini": mock_llm},
        registry=registry,
        budget_enforcer=InMemoryBudgetPolicyEnforcer(
            allow_paid_inference=False,
            daily_budget_usd=Decimal("0.00"),
            per_job_max_cost_usd=Decimal("0.00"),
        ),
    )

    story_repo = PostgresStoryBibleRepository(pg_session_factory)
    series_id = story_repo.create_series_from_arc(
        workspace_id=ws_id,
        channel_id=ch_id,
        arc=_make_arc(),
    )

    approval_svc = ApprovalService(
        signing_key=_TEST_SIGNING_KEY,
        authorized_reviewers={"owner"},
    )
    run_lifecycle = ProductionRunLifecycleService(
        pg_session_factory,
        approval_service=approval_svc,
    )
    job_queue = PostgresJobQueue(pg_session_factory)
    worker_registry = WorkerRegistryService(pg_session_factory)
    fiction_engine = FictionEngine(llm=llm_svc, repository=story_repo)
    orchestrator = AutonomousFilmOrchestrator(
        session_factory=pg_session_factory,
        fiction_engine=fiction_engine,
        run_lifecycle=run_lifecycle,
        job_queue=job_queue,
        story_bible_repo=story_repo,
    )

    # 1. Start Episode 1 via AutonomousFilmOrchestrator
    res1 = orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=1,
        profile_name="gemini_free",
        idempotency_key="orch-cellar:ep1:v1",
        target_duration_sec=60,
    )
    assert res1.run_status == ProductionRunStatus.PRODUCING_ASSETS
    assert res1.reused_existing_run is False
    assert mock_llm.calls == 1

    # 2. Idempotent retry with identical inputs reuses run & job with ZERO extra LLM calls
    res1_retry = orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=1,
        profile_name="gemini_free",
        idempotency_key="orch-cellar:ep1:v1",
        target_duration_sec=60,
    )
    assert res1_retry.reused_existing_run is True
    assert res1_retry.production_run_id == res1.production_run_id
    assert res1_retry.render_job_id == res1.render_job_id
    assert res1_retry.production_package_sha256 == res1.production_package_sha256
    assert mock_llm.calls == 1

    # 3. Conflicting inputs with same idempotency_key MUST be rejected
    with pytest.raises(ValidationGateError, match="Conflicting idempotency_key"):
        orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=2,
            profile_name="gemini_free",
            idempotency_key="orch-cellar:ep1:v1",
        )

    # 4. Episode 2 blocked while Episode 1 is still PRODUCING_ASSETS
    with pytest.raises(ValidationGateError, match="prerequisite Episode 1"):
        orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=2,
            profile_name="gemini_free",
            idempotency_key="orch-cellar:ep2:v1",
        )

    # 5. Execute Episode 1 render job via MediaRenderWorker -> reaches AWAITING_APPROVAL
    store = LocalObjectStorageAdapter(root_dir=tmp_path / "obj_store")
    store.ensure_bucket()
    ckpt_store = PostgresProductionCheckpointStore(
        session_factory=pg_session_factory,
        storage=store,
    )
    ref_resolver = PostgresVisualReferenceResolver(
        session_factory=pg_session_factory,
        storage=store,
    )
    pipeline = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=SyntheticVisualAdapter(),
        bgm=SyntheticBGMAdapter(),
        storage=store,
        duration_policy=FILM_DURATION_POLICY,
        shot_plan_qa_reviewer=_FakeVisualQAReviewer(),
        reference_resolver=ref_resolver,
        checkpoint_store=ckpt_store,
        allow_placeholder_visuals=True,
    )
    reg = worker_registry.register_worker(
        hostname="orch-worker",
        os_platform="linux",
        app_version="0.1.0",
        capabilities=["ffmpeg_cpu"],
        actor="operator",
    )
    worker = MediaRenderWorker(
        worker_id=reg.worker.worker_id,
        bearer_token=SecretStr(reg.bearer_token.get_secret_value()),
        session_factory=pg_session_factory,
        job_queue=job_queue,
        worker_registry=worker_registry,
        run_lifecycle=run_lifecycle,
        pipeline=pipeline,
        scratch_dir=tmp_path / "scratch",
        prefer_qsv=False,
    )
    outcome1 = worker.run_once()
    assert outcome1 is not None
    assert outcome1.outcome == "SUCCEEDED"
    assert outcome1.final_video_artifact_id is not None
    assert outcome1.final_video_sha256 is not None

    with session_scope(pg_session_factory) as session:
        run1_row = session.get(ProductionRun, res1.production_run_id)
        approvals = list(
            session.scalars(
                select(ApprovalRecord).where(
                    ApprovalRecord.production_run_id == res1.production_run_id
                )
            )
        )
        assert run1_row is not None
        assert run1_row.status == ProductionRunStatus.AWAITING_APPROVAL.value
        assert approvals == []  # Never auto-approved or auto-published!

    # 6. Episode 2 still blocked while Episode 1 is AWAITING_APPROVAL
    with pytest.raises(ValidationGateError, match="AWAITING_APPROVAL"):
        orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=2,
            profile_name="gemini_free",
            idempotency_key="orch-cellar:ep2:v1",
        )

    # 7. Explicit human HMAC approval unlocks Episode 2
    bundle1 = PublishBundle(
        workspace_id=ws_id,
        channel_id=ch_id,
        production_run_id=res1.production_run_id,
        video_artifact_id=outcome1.final_video_artifact_id,
        video_sha256=outcome1.final_video_sha256,
        title="Ep 1 Approved",
        tags=("thriller",),
    )
    with session_scope(pg_session_factory) as session:
        approval_svc.record_decision_in_session(
            session,
            bundle=bundle1,
            decision=ApprovalDecision.APPROVED,
            reviewer_id="owner",
        )
        run_lifecycle.transition_run_in_session(
            session,
            workspace_id=ws_id,
            production_run_id=res1.production_run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=bundle1,
            live_video_sha256=outcome1.final_video_sha256,
        )

    # 8. Episode 2 now succeeds with cross-episode hydrated prop & clue payoff, stops at AWAITING_APPROVAL
    res2 = orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=2,
        profile_name="gemini_free",
        idempotency_key="orch-cellar:ep2:v1",
        target_duration_sec=60,
    )
    assert res2.run_status == ProductionRunStatus.PRODUCING_ASSETS
    assert mock_llm.calls == 2

    outcome2 = worker.run_once()
    assert outcome2 is not None
    assert outcome2.outcome == "SUCCEEDED"
    with session_scope(pg_session_factory) as session:
        run2_row = session.get(ProductionRun, res2.production_run_id)
        assert run2_row is not None
        assert run2_row.status == ProductionRunStatus.AWAITING_APPROVAL.value


def test_orchestrator_recovers_partial_failure_between_package_save_and_job_enqueue(
    pg_session_factory: sessionmaker[Session],
) -> None:
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"rec-ws-{ws_id.hex[:8]}", name="Rec WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    registry = ModelProfileRegistry(
        profiles={
            "gemini_free": ModelProfile(
                profile_name="gemini_free",
                provider="gemini",
                model_name="gemini-2.5-flash",
                is_paid_tier=False,
                fallback_profiles=(),
            )
        }
    )
    mock_llm = _QueueMockLLMProvider([_ep1_json()])
    llm_svc = StructuredLLMService(
        providers={"gemini": mock_llm},
        registry=registry,
        budget_enforcer=InMemoryBudgetPolicyEnforcer(
            allow_paid_inference=False,
            daily_budget_usd=Decimal("0.00"),
            per_job_max_cost_usd=Decimal("0.00"),
        ),
    )
    story_repo = PostgresStoryBibleRepository(pg_session_factory)
    series_id = story_repo.create_series_from_arc(
        workspace_id=ws_id, channel_id=ch_id, arc=_make_arc()
    )
    run_lifecycle = ProductionRunLifecycleService(pg_session_factory)
    job_queue = PostgresJobQueue(pg_session_factory)
    fiction_engine = FictionEngine(llm=llm_svc, repository=story_repo)
    orchestrator = AutonomousFilmOrchestrator(
        session_factory=pg_session_factory,
        fiction_engine=fiction_engine,
        run_lifecycle=run_lifecycle,
        job_queue=job_queue,
        story_bible_repo=story_repo,
    )

    # First run succeeds, then simulate partial failure by deleting the Job row while run+package remain
    idem_key = "partial-recover:ep1"
    res_first = orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=1,
        profile_name="gemini_free",
        idempotency_key=idem_key,
    )
    assert mock_llm.calls == 1

    with session_scope(pg_session_factory) as session:
        job_row = session.get(Job, res_first.render_job_id)
        assert job_row is not None
        session.delete(job_row)

    # Retry with same idempotency_key recovers & enqueues render job without re-running LLM!
    res_recovered = orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=1,
        profile_name="gemini_free",
        idempotency_key=idem_key,
    )
    assert res_recovered.reused_existing_run is True
    assert res_recovered.production_run_id == derive_orchestration_run_id(
        workspace_id=ws_id, idempotency_key=idem_key
    )
    assert res_recovered.production_package_sha256 == res_first.production_package_sha256
    assert mock_llm.calls == 1

    # Failed Episode 1 blocks Episode 2
    run_lifecycle.transition_run(
        workspace_id=ws_id,
        production_run_id=res_recovered.production_run_id,
        target_status=ProductionRunStatus.FAILED,
        actor="worker",
        reason="simulated render failure",
    )
    with pytest.raises(ValidationGateError, match="FAILED"):
        orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=2,
            profile_name="gemini_free",
            idempotency_key="partial-recover:ep2",
        )
