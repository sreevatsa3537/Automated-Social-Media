"""Full PostgreSQL 16 + S3/LocalStorage + FFmpeg E2E acceptance suite for Orchestrator."""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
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
    CameraComposition,
    CharacterBlocking,
    ProductionPackageV2,
    PropPlacement,
    ShotContinuityRef,
    ShotPlan,
    ShotPlanBatch,
    ShotVisualConstraints,
    ShotVisualQAResult,
    SpatialRelationship,
    VisualContinuitySpec,
    VisualQACheckResult,
    parse_production_package,
)
from media_platform.control.approvals import ApprovalService, PublishBundle
from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.control.checkpoints import PostgresProductionCheckpointStore
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.runs import ProductionRunLifecycleService
from media_platform.control.visual_references import PostgresVisualReferenceResolver
from media_platform.control.workers import WorkerRegistryService
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.db.models.core import (
    ApprovalDecision,
    ApprovalRecord,
    Artifact,
    Channel,
    Job,
    JobStatus,
    ProductionRun,
    ProductionRunStatus,
    Workspace,
)
from media_platform.db.models.fiction import (
    CharacterRole,
    EpistemicState,
    FactCategory,
    StoryEpisode,
)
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
    VisualDirector,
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
            recurring_environment_details=("wooden stairs", "concrete wall"),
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


def _make_shot_for_ep1(scene_index: int, *, prop_state: str, mode: str) -> ShotPlan:
    return ShotPlan(
        shot_id=f"orch-cellar:ep001:s{scene_index:02d}:v1",
        episode_number=1,
        scene_index=scene_index,
        plan_version=1,
        script_beat_id=f"ep001_beat_{scene_index:02d}",
        narration_excerpt=f"Maya investigates the rotary phone in scene {scene_index}.",
        dramatic_purpose=f"Reveal clue in scene {scene_index}.",
        required_visual_evidence=f"Maya with rotary_telephone ({prop_state}) in cellar_room",
        environment_layout="Concrete cellar_room with wooden stairs and concrete wall.",
        character_blocking=(
            CharacterBlocking(
                character_id="Maya",
                position_in_scene="beside wooden stairs",
                body_orientation="angled toward stairs",
                gaze_direction="looking at rotary_telephone",
                pose="kneeling",
                physical_action="inspecting the rotary telephone cord under flashlight",
                interacting_with_props=("rotary_telephone",),
                wardrobe_anchor="damp charcoal raincoat",
            ),
        ),
        prop_placements=(
            PropPlacement(
                prop_id="rotary_telephone",
                spatial_location="concrete floor beside wooden stairs",
                state=prop_state,
                interaction_mode=mode,  # type: ignore[arg-type]
            ),
        ),
        spatial_relationships=(
            SpatialRelationship(
                subject_id="rotary_telephone",
                relation="beneath",
                object_id="wooden stairs",
                coordinate_frame="SCENE",
            ),
        ),
        camera=CameraComposition(
            shot_size="medium",
            camera_angle="low_angle",
            camera_position="two meters right of wooden stairs",
            subject_framing="Maya left third, rotary_telephone lower right",
            midground="Maya kneeling beside wooden stairs",
            focus_hierarchy="sharp on rotary_telephone",
        ),
        constraints=ShotVisualConstraints(
            required_visible_details=("wooden stairs", "rotary telephone"),
            lighting_requirements="cold handheld LED flashlight beam",
        ),
        continuity=ShotContinuityRef(
            location_id="cellar_room",
            environment_type="interior",
            time_of_day="night",
            previous_reference_scene=scene_index - 1 if scene_index > 0 else None,
        ),
    )


def _ep1_shot_chunks_json() -> list[str]:
    c1 = ShotPlanBatch(
        episode_number=1,
        shots=(
            _make_shot_for_ep1(0, prop_state="intact on floor", mode="reaching"),
            _make_shot_for_ep1(1, prop_state="handset lifted", mode="held"),
        ),
    )
    c2 = ShotPlanBatch(
        episode_number=1,
        shots=(_make_shot_for_ep1(2, prop_state="handset lifted", mode="held"),),
    )
    return [json.dumps(c1.model_dump(mode="json")), json.dumps(c2.model_dump(mode="json"))]


def _make_llm_service(payloads: list[str]) -> tuple[_QueueMockLLMProvider, StructuredLLMService]:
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
    mock_llm = _QueueMockLLMProvider(payloads)
    svc = StructuredLLMService(
        providers={"gemini": mock_llm},
        registry=registry,
        budget_enforcer=InMemoryBudgetPolicyEnforcer(
            allow_paid_inference=False,
            daily_budget_usd=Decimal("0.00"),
            per_job_max_cost_usd=Decimal("0.00"),
        ),
    )
    return mock_llm, svc


def test_autonomous_film_orchestrator_full_e2e_idempotency_sequencing_and_approval_gate(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"orch-ws-{ws_id.hex[:8]}", name="Orch WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    mock_llm, llm_svc = _make_llm_service([_ep1_json(), _ep2_json()])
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
    assert res1.render_job_status == JobStatus.PENDING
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
    assert res1_retry.render_job_status == JobStatus.PENDING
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


def test_stage1_exact_package_recovery_preserves_shot_plan_batch_and_rejects_hash_mismatch(
    pg_session_factory: sessionmaker[Session],
) -> None:
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"s1-ws-{ws_id.hex[:8]}", name="S1 WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    mock_llm, llm_svc = _make_llm_service([_ep1_json(), *_ep1_shot_chunks_json()])
    story_repo = PostgresStoryBibleRepository(pg_session_factory)
    series_id = story_repo.create_series_from_arc(
        workspace_id=ws_id, channel_id=ch_id, arc=_make_arc()
    )
    run_lifecycle = ProductionRunLifecycleService(pg_session_factory)
    job_queue = PostgresJobQueue(pg_session_factory)
    visual_director = VisualDirector(llm=llm_svc)
    fiction_engine = FictionEngine(
        llm=llm_svc,
        repository=story_repo,
        visual_director=visual_director,
    )

    # Inject a simulated process crash AFTER Story Bible commit, BEFORE ProductionRun package save
    orig_transition = run_lifecycle.transition_run_in_session
    crash_state = {"armed": True}

    def _crashing_transition(session: Session, **kwargs: Any) -> Any:
        if (
            crash_state["armed"]
            and kwargs.get("target_status") == ProductionRunStatus.PRODUCING_ASSETS
            and kwargs.get("production_package") is not None
        ):
            crash_state["armed"] = False
            raise RuntimeError("simulated_crash_before_run_package_save")
        return orig_transition(session, **kwargs)

    run_lifecycle.transition_run_in_session = _crashing_transition  # type: ignore[method-assign]

    orchestrator = AutonomousFilmOrchestrator(
        session_factory=pg_session_factory,
        fiction_engine=fiction_engine,
        run_lifecycle=run_lifecycle,
        job_queue=job_queue,
        story_bible_repo=story_repo,
    )

    idem_key = "stage1-crash:ep1:v2"
    with pytest.raises(RuntimeError, match="simulated_crash_before_run_package_save"):
        orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=1,
            profile_name="gemini_free",
            idempotency_key=idem_key,
        )
    # 1 script draft call + 2 VisualDirector chunk calls = 3 total LLM calls
    assert mock_llm.calls == 3

    # Verify StoryEpisode committed hash exists while ProductionRun still has no package
    run_id = derive_orchestration_run_id(workspace_id=ws_id, idempotency_key=idem_key)
    with session_scope(pg_session_factory) as session:
        ep_row = session.scalar(
            select(StoryEpisode).where(
                StoryEpisode.series_id == series_id,
                StoryEpisode.episode_number == 1,
            )
        )
        run_row = session.get(ProductionRun, run_id)
        assert ep_row is not None and ep_row.production_package_sha256 is not None
        committed_sha = ep_row.production_package_sha256
        assert run_row is not None and run_row.production_package is None

    # Retry the exact same orchestration request: MUST recover exact package + ShotPlanBatch
    recovered = orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=1,
        profile_name="gemini_free",
        idempotency_key=idem_key,
    )
    assert recovered.reused_existing_run is True
    assert recovered.production_run_id == run_id
    assert recovered.production_package_sha256 == committed_sha
    assert mock_llm.calls == 3  # ZERO extra script or VisualDirector LLM calls!

    with session_scope(pg_session_factory) as session:
        persisted_run = session.get(ProductionRun, run_id)
        assert persisted_run is not None and isinstance(persisted_run.production_package, dict)
        parsed = parse_production_package(persisted_run.production_package)
        assert isinstance(parsed, ProductionPackageV2)
        assert parsed.shot_plan_batch is not None
        assert len(parsed.shot_plan_batch.shots) == 3
        assert parsed.canonical_sha256() == committed_sha

    # Verify hash mismatch fails closed when StoryEpisode hash disagrees with recovered package
    with session_scope(pg_session_factory) as session:
        ep_row = session.scalar(
            select(StoryEpisode).where(
                StoryEpisode.series_id == series_id,
                StoryEpisode.episode_number == 1,
            )
        )
        persisted_run = session.get(ProductionRun, run_id)
        assert ep_row is not None and persisted_run is not None
        ep_row.production_package_sha256 = "0" * 64
        persisted_run.production_package = None
        persisted_run.status = ProductionRunStatus.SCRIPTING.value

    with pytest.raises(ValidationGateError, match="disagrees with StoryEpisode committed hash"):
        orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=1,
            profile_name="gemini_free",
            idempotency_key=idem_key,
        )


def test_stage2_version_matched_episode_approval_sequencing(
    pg_session_factory: sessionmaker[Session],
) -> None:
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"s2-ws-{ws_id.hex[:8]}", name="S2 WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    _mock_llm, llm_svc = _make_llm_service([_ep1_json(), _ep2_json()])
    story_repo = PostgresStoryBibleRepository(pg_session_factory)
    series_id = story_repo.create_series_from_arc(
        workspace_id=ws_id, channel_id=ch_id, arc=_make_arc()
    )
    approval_svc = ApprovalService(signing_key=_TEST_SIGNING_KEY, authorized_reviewers={"owner"})
    run_lifecycle = ProductionRunLifecycleService(
        pg_session_factory, approval_service=approval_svc
    )
    job_queue = PostgresJobQueue(pg_session_factory)
    fiction_engine = FictionEngine(llm=llm_svc, repository=story_repo)
    orchestrator = AutonomousFilmOrchestrator(
        session_factory=pg_session_factory,
        fiction_engine=fiction_engine,
        run_lifecycle=run_lifecycle,
        job_queue=job_queue,
        story_bible_repo=story_repo,
    )

    # Start Ep 1 v1 and mark it APPROVED via real HMAC approval
    res_v1 = orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=1,
        profile_name="gemini_free",
        idempotency_key="seq:ep1:v1",
    )
    vid_art_id = uuid.uuid4()
    vid_sha = "a" * 64
    with session_scope(pg_session_factory) as session:
        run_v1 = session.get(ProductionRun, res_v1.production_run_id)
        assert run_v1 is not None and isinstance(run_v1.production_package, dict)
        pkg_v1_dict = dict(run_v1.production_package)
        run_v1.status = ProductionRunStatus.AWAITING_APPROVAL.value
        session.add(
            Artifact(
                id=vid_art_id,
                workspace_id=ws_id,
                production_run_id=res_v1.production_run_id,
                artifact_type="final_video",
                storage_uri="local://media-artifacts/ep1.mp4",
                sha256_hash=vid_sha,
                byte_size=1024,
            )
        )
        session.flush()
        bundle = PublishBundle(
            workspace_id=ws_id,
            channel_id=ch_id,
            production_run_id=res_v1.production_run_id,
            video_artifact_id=vid_art_id,
            video_sha256=vid_sha,
            title="Ep 1 v1",
        )
        approval_svc.record_decision_in_session(
            session, bundle=bundle, decision=ApprovalDecision.APPROVED, reviewer_id="owner"
        )
        run_lifecycle.transition_run_in_session(
            session,
            workspace_id=ws_id,
            production_run_id=res_v1.production_run_id,
            target_status=ProductionRunStatus.APPROVED,
            actor="owner",
            publish_bundle=bundle,
            live_video_sha256=vid_sha,
        )

    # Create a newer v2 package for Episode 1 (different hook_text -> different canonical SHA-256)
    pkg_v2_dict = dict(pkg_v1_dict)
    pkg_v2_dict["hook_text"] = "Revised hook text for Episode 1 version two."
    pkg_v2_sha = parse_production_package(pkg_v2_dict).canonical_sha256()
    assert pkg_v2_sha != res_v1.production_package_sha256

    run_v2_id = uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        ep1_row = session.scalar(
            select(StoryEpisode).where(
                StoryEpisode.series_id == series_id, StoryEpisode.episode_number == 1
            )
        )
        assert ep1_row is not None
        ep1_row.production_package_sha256 = pkg_v2_sha
        session.add(
            ProductionRun(
                id=run_v2_id,
                workspace_id=ws_id,
                channel_id=ch_id,
                engine_type="FICTION",
                episode_id=ep1_row.id,
                status=ProductionRunStatus.AWAITING_APPROVAL.value,
                production_package=pkg_v2_dict,
                created_at=datetime.now(UTC) + timedelta(seconds=10),
            )
        )

    # Case 1: Approved old v1 + newer v2 AWAITING_APPROVAL -> BLOCK Episode 2
    with pytest.raises(ValidationGateError, match="AWAITING_APPROVAL"):
        orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=2,
            profile_name="gemini_free",
            idempotency_key="seq:ep2:v1",
        )

    # Case 2: Approved old v1 + newer v2 FAILED -> BLOCK Episode 2
    with session_scope(pg_session_factory) as session:
        r2 = session.get(ProductionRun, run_v2_id)
        assert r2 is not None
        r2.status = ProductionRunStatus.FAILED.value

    with pytest.raises(ValidationGateError, match="FAILED"):
        orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=2,
            profile_name="gemini_free",
            idempotency_key="seq:ep2:v1",
        )

    # Case 3: Latest run APPROVED, but StoryEpisode committed hash differs -> BLOCK Episode 2
    with session_scope(pg_session_factory) as session:
        r2 = session.get(ProductionRun, run_v2_id)
        ep1_row = session.scalar(
            select(StoryEpisode).where(
                StoryEpisode.series_id == series_id, StoryEpisode.episode_number == 1
            )
        )
        assert r2 is not None and ep1_row is not None
        r2.status = ProductionRunStatus.APPROVED.value
        ep1_row.production_package_sha256 = "f" * 64

    with pytest.raises(ValidationGateError, match="does not match the currently committed"):
        orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=2,
            profile_name="gemini_free",
            idempotency_key="seq:ep2:v1",
        )

    # Case 4: Matching approved v2 hash -> ALLOW Episode 2
    with session_scope(pg_session_factory) as session:
        ep1_row = session.scalar(
            select(StoryEpisode).where(
                StoryEpisode.series_id == series_id, StoryEpisode.episode_number == 1
            )
        )
        assert ep1_row is not None
        ep1_row.production_package_sha256 = pkg_v2_sha

    res_ep2 = orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=2,
        profile_name="gemini_free",
        idempotency_key="seq:ep2:v1",
    )
    assert res_ep2.episode_number == 2
    assert res_ep2.run_status == ProductionRunStatus.PRODUCING_ASSETS


def test_stage3_existing_job_states_and_partial_failure_recovery(
    pg_session_factory: sessionmaker[Session],
) -> None:
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"s3-ws-{ws_id.hex[:8]}", name="S3 WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    mock_llm, llm_svc = _make_llm_service([_ep1_json()])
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

    idem_key = "stage3-jobs:ep1"
    res = orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=1,
        profile_name="gemini_free",
        idempotency_key=idem_key,
    )
    assert mock_llm.calls == 1

    # Active/retryable/succeeded states return cleanly with exact render_job_status
    for reusable_status in (
        JobStatus.PENDING,
        JobStatus.LEASED,
        JobStatus.RUNNING,
        JobStatus.FAILED_RETRYABLE,
        JobStatus.SUCCEEDED,
    ):
        with session_scope(pg_session_factory) as session:
            job_row = session.get(Job, res.render_job_id)
            assert job_row is not None
            job_row.status = reusable_status.value
        again = orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=1,
            profile_name="gemini_free",
            idempotency_key=idem_key,
        )
        assert again.reused_existing_run is True
        assert again.render_job_id == res.render_job_id
        assert again.render_job_status == reusable_status

    # Terminal CANCELLED and QUARANTINED_DEAD_LETTER states MUST fail closed
    for terminal_status in (JobStatus.CANCELLED, JobStatus.QUARANTINED_DEAD_LETTER):
        with session_scope(pg_session_factory) as session:
            job_row = session.get(Job, res.render_job_id)
            assert job_row is not None
            job_row.status = terminal_status.value
        with pytest.raises(ValidationGateError, match=terminal_status.value):
            orchestrator.start_episode_production(
                workspace_id=ws_id,
                channel_id=ch_id,
                series_id=series_id,
                episode_number=1,
                profile_name="gemini_free",
                idempotency_key=idem_key,
            )

    # Tampered job payload package hash MUST raise SecurityViolationError
    with session_scope(pg_session_factory) as session:
        job_row = session.get(Job, res.render_job_id)
        assert job_row is not None
        job_row.status = JobStatus.PENDING.value
        job_row.payload = {"production_package_sha256": "0" * 64}

    with pytest.raises(SecurityViolationError, match="payload package digest disagrees"):
        orchestrator.start_episode_production(
            workspace_id=ws_id,
            channel_id=ch_id,
            series_id=series_id,
            episode_number=1,
            profile_name="gemini_free",
            idempotency_key=idem_key,
        )

    # Simulate partial failure: delete Job row while ProductionRun + package remain -> recovers
    with session_scope(pg_session_factory) as session:
        job_row = session.get(Job, res.render_job_id)
        assert job_row is not None
        session.delete(job_row)

    recovered = orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=1,
        profile_name="gemini_free",
        idempotency_key=idem_key,
    )
    assert recovered.reused_existing_run is True
    assert recovered.render_job_status == JobStatus.PENDING
    assert recovered.production_package_sha256 == res.production_package_sha256
    assert mock_llm.calls == 1
