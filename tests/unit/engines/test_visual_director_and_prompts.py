"""Unit tests for PR #16 Commit 2B: VisualDirector, V2 ShotPlanBatch, Prompt Compiler & Runtime."""

from __future__ import annotations

import json
import uuid
from collections import deque
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from media_platform.contracts import (
    AudioMixDirective,
    CameraComposition,
    CharacterBlocking,
    ProductionPackageV1,
    ProductionPackageV2,
    PropPlacement,
    PublishMetadata,
    SceneDirective,
    ShotContinuityRef,
    ShotPlan,
    ShotPlanBatch,
    ShotVisualConstraints,
    SpatialRelationship,
    VisualContinuitySpec,
    parse_production_package,
)
from media_platform.core.config import PlatformSettings
from media_platform.core.errors import QuotaExceededError, ValidationGateError
from media_platform.db.models.fiction import CharacterRole, FactCategory
from media_platform.engines.fiction import (
    CharacterProfile,
    EpisodeOutline,
    EpisodeScriptDraft,
    FictionEngine,
    InMemoryStoryBibleRepository,
    PropRecord,
    PropStateChange,
    ScriptBeat,
    SeasonArcPlan,
    StoryBibleSnapshot,
    StoryFactSpec,
    VisualDirector,
    build_deterministic_shot_id,
    build_script_beat_id,
    compile_production_package,
)
from media_platform.ports.llm import ModelProfileRegistry, StructuredGenerationResult
from media_platform.production import ScenePlanner, compile_shot_plan_visual_prompt
from media_platform.runtime import PlatformContainer


class _FakeStructuredLLM:
    """Deterministic zero-network StructuredLLMGeneratorPort double."""

    def __init__(
        self,
        responses: list[BaseModel | Exception],
        *,
        in_tokens: int = 120,
        out_tokens: int = 180,
        latency_ms: int = 45,
        cost_usd: Decimal = Decimal("0.000000"),
    ) -> None:
        self._queue: deque[BaseModel | Exception] = deque(responses)
        self._in_tokens = in_tokens
        self._out_tokens = out_tokens
        self._latency_ms = latency_ms
        self._cost_usd = cost_usd
        self.calls: list[dict[str, Any]] = []

    def generate_structured[ModelT: BaseModel](
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        profile_name: str,
        response_model: type[ModelT],
        system_prompt: str,
        user_prompt: str,
        max_repair_attempts: int = 2,
        use_cache: bool = True,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> StructuredGenerationResult[ModelT]:
        self.calls.append(
            {
                "workspace_id": workspace_id,
                "production_run_id": production_run_id,
                "profile_name": profile_name,
                "response_model": response_model,
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "max_repair_attempts": max_repair_attempts,
                "use_cache": use_cache,
                "temperature": temperature,
                "max_output_tokens": max_output_tokens,
            }
        )
        nxt = self._queue.popleft()
        if isinstance(nxt, Exception):
            raise nxt
        parsed = response_model.model_validate(nxt.model_dump(mode="python"))
        return StructuredGenerationResult(
            parsed=parsed,
            profile_name=profile_name,
            provider="gemini",
            model_name="gemini-2.5-flash",
            cache_hit=False,
            attempts=1,
            repair_attempts=0,
            total_input_tokens=self._in_tokens,
            total_output_tokens=self._out_tokens,
            total_latency_ms=self._latency_ms,
            total_cost_usd=self._cost_usd,
        )


def _basement_bible() -> VisualContinuitySpec:
    return VisualContinuitySpec(
        primary_location_id="abandoned_basement",
        primary_location_description="Windowless concrete basement with wooden staircase",
        environment_type="interior",
        time_of_day="night",
        lighting_source="narrow handheld LED flashlight beam",
        lighting_palette="deep charcoal shadows, cold slate blue",
        color_grade="desaturated 35mm analog noir",
        cinematic_style_anchor="claustrophobic nocturnal thriller",
        character_visual_signatures={"Mara": "Woman in damp charcoal raincoat"},
        recurring_environment_details=("wooden staircase", "stairwell alcove", "concrete floor"),
        forbidden_visual_elements=("sunny meadow", "front yard"),
    )


def _make_snapshot(*, with_bible: bool = True) -> StoryBibleSnapshot:
    return StoryBibleSnapshot(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        series_id=uuid.uuid4(),
        series_slug="cellar-line",
        series_title="The Cellar Line",
        premise="Mara investigates an impossible working telephone inside her locked basement.",
        tone_guide="Grounded claustrophobic noir.",
        total_planned_episodes=3,
        as_of_episode=0,
        characters={
            "Mara": CharacterProfile(
                name="Mara",
                role=CharacterRole.PROTAGONIST,
                voice_id="prof_mara_01",
                visual_signature="Woman in damp charcoal raincoat",
            )
        },
        facts={
            "phone_disconnected": StoryFactSpec(
                fact_key="phone_disconnected",
                summary="The basement phone line was cut ten years ago.",
                category=FactCategory.CLUE,
            )
        },
        knowledge_history=(),
        outlines={
            1: EpisodeOutline(
                episode_number=1,
                title="Ep 1: Beneath the Stairs",
                synopsis="Mara finds and reaches for the ringing rotary phone beneath the stairs.",
                hook_premise="A disconnected rotary phone rings beneath the wooden staircase.",
                cliffhanger_hook="Her own voice whispers from the earpiece.",
                featured_characters=("Mara",),
                target_duration_sec=45,
            )
        },
        timeline_events=(),
        narrator_tts_provider="voicestudio",
        narrator_tts_model="omnivoice",
        narrator_voice_profile_id="prof_narrator_01",
        visual_continuity=_basement_bible() if with_bible else None,
        max_film_duration_sec=300,
    )


def _make_draft() -> EpisodeScriptDraft:
    return EpisodeScriptDraft(
        episode_number=1,
        title="Ep 1: Beneath the Stairs",
        hook_line="The disconnected basement telephone rang once beneath the wooden stairs.",
        protagonist_goal="Trace who is calling from inside the sealed basement.",
        personal_stakes="If someone is already inside the cellar, the exit is blocked.",
        target_duration_sec=45,
        initial_props=(
            PropRecord(
                prop_id="rotary_telephone",
                description="dusty black rotary telephone",
                location_id="abandoned_basement",
                state="intact on floor",
                holder=None,
                introduced_scene_index=0,
            ),
        ),
        beats=(
            ScriptBeat(
                scene_index=0,
                speaker="NARRATOR",
                narration_text=(
                    "Mara cautiously stepped down into the abandoned basement and spotted an "
                    "old black rotary telephone ringing directly beneath the wooden staircase "
                    "while her flashlight beam cut through the cold concrete alcove."
                ),
                visual_prompt="Vague dark room with phone",
                camera_motion="zoom_in",
                transition_in="cut",
                target_duration_sec=8.0,
                characters_present=("Mara",),
                narrative_function="hook_anomaly",
                protagonist_objective="Locate the impossible ringing sound.",
                action="Mara sweeps her flashlight under the wooden staircase.",
                information_revealed="A rotary telephone rests intact beneath the stairs.",
                consequence="Mara crouches beside the bottom stair riser to inspect it.",
            ),
            ScriptBeat(
                scene_index=1,
                speaker="NARRATOR",
                narration_text=(
                    "Crouching beside the bottom riser, Mara slowly reached her right hand "
                    "toward the dusty rotary handset beneath the stairs as the line clicked "
                    "open by itself in the damp silence of the cellar."
                ),
                visual_prompt="Person reaching in basement",
                camera_motion="pan_right",
                transition_in="fade",
                target_duration_sec=8.0,
                characters_present=("Mara",),
                narrative_function="discovery",
                action="Mara extends her hand toward the rotary telephone handset.",
                information_revealed="The receiver clicks off-hook before she touches it.",
                cause_from_previous_beat="Spotting the ringing phone beneath the staircase.",
                consequence="Mara freezes and lifts the handset to her ear.",
                prop_changes=(
                    PropStateChange(
                        prop_id="rotary_telephone",
                        new_state="handset lifted",
                        new_holder="Mara",
                        reason="Mara lifts the ringing receiver off the cradle.",
                    ),
                ),
            ),
            ScriptBeat(
                scene_index=2,
                speaker="Mara",
                narration_text=(
                    "Holding the cold handset to her ear, Mara heard her own voice breathing "
                    "from the stairwell alcove behind the concrete wall while the heavy cellar "
                    "latch shifted slowly above the steps in the dark."
                ),
                visual_prompt="Close up woman holding phone",
                camera_motion="zoom_out",
                transition_in="dissolve",
                target_duration_sec=8.0,
                characters_present=("Mara",),
                narrative_function="payoff",
                action="Mara presses the handset to her ear and glances toward the alcove.",
                information_revealed="Her own live voice is playing from inside the basement.",
                cause_from_previous_beat="Lifting the receiver from the cradle.",
                consequence="Mara realizes someone recorded her inside the locked room.",
            ),
        ),
        voice_id="prof_narrator_01",
        publish_title="The Telephone Beneath the Basement Stairs",
        publish_tags=("thriller", "shorts"),
    )


def _make_shot(
    *,
    scene_index: int,
    prop_state: str = "intact on floor",
    interaction_mode: str = "reaching",
    wardrobe: str = "damp charcoal raincoat",
    action: str = "slowly reaching right hand toward rotary telephone",
    extra_rel_obj: str = "wooden staircase",
    shot_id: str | None = None,
) -> ShotPlan:
    return ShotPlan(
        shot_id=shot_id or f"llm_raw_s{scene_index:02d}",
        episode_number=1,
        scene_index=scene_index,
        plan_version=1,
        script_beat_id="llm_raw_beat",
        narration_excerpt=f"Narration for basement scene {scene_index}.",
        dramatic_purpose=f"Reveal escalating cellar mystery in scene {scene_index}.",
        required_visual_evidence=(
            f"Mara beside wooden staircase with rotary_telephone ({prop_state})"
        ),
        environment_layout="Concrete abandoned basement with wooden staircase and recessed alcove.",
        character_blocking=(
            CharacterBlocking(
                character_id="Mara",
                position_in_scene="left foreground beside bottom stair riser",
                body_orientation="angled three-quarters toward stairwell alcove",
                gaze_direction="looking down at rotary telephone",
                pose="crouching",
                physical_action=action,
                interacting_with_props=("rotary_telephone",),
                facial_expression="tense focus",
                wardrobe_anchor=wardrobe,
            ),
        ),
        prop_placements=(
            PropPlacement(
                prop_id="rotary_telephone",
                spatial_location="concrete floor beneath wooden staircase",
                state=prop_state,
                interaction_mode=interaction_mode,  # type: ignore[arg-type]
                continuity_note="coiled cord runs along baseboard",
            ),
        ),
        spatial_relationships=(
            SpatialRelationship(
                subject_id="Mara",
                relation="left_of",
                object_id=extra_rel_obj,
                coordinate_frame="CAMERA",
                mandatory=True,
                provenance="visual_director",
            ),
            SpatialRelationship(
                subject_id="rotary_telephone",
                relation="beneath",
                object_id="wooden staircase",
                coordinate_frame="SCENE",
                mandatory=True,
                provenance="script_beat",
            ),
            SpatialRelationship(
                subject_id="Mara",
                relation="reaching_towards",
                object_id="rotary_telephone",
                coordinate_frame="SCENE",
                mandatory=True,
                provenance="script_beat",
            ),
        ),
        camera=CameraComposition(
            shot_size="medium",
            camera_angle="low_angle",
            camera_position="low tripod two meters right of stairs",
            subject_framing="Mara left third, telephone lower right midground",
            foreground="wooden stair rail edge",
            midground="Mara reaching toward rotary telephone beneath stairs",
            background="damp concrete wall",
            focus_hierarchy="sharp on Mara hand and rotary telephone",
            camera_motion="zoom_in",
        ),
        constraints=ShotVisualConstraints(
            required_visible_details=("wooden staircase", "black rotary telephone on floor"),
            negative_constraints=("daylight", "telephone on table"),
            lighting_requirements="cold handheld LED flashlight beam in night basement",
            environmental_requirements="windowless abandoned concrete basement interior",
            appearance_constraints=("Mara wears damp charcoal raincoat",),
            style_constraints="desaturated 35mm analog noir",
        ),
        continuity=ShotContinuityRef(
            location_id="abandoned_basement",
            environment_type="interior",
            time_of_day="night",
            previous_reference_scene=scene_index - 1 if scene_index > 0 else None,
            reference_asset_ids=(),
            transition_reason="",
        ),
    )


def test_visual_director_sequential_batching_continuity_deterministic_ids_and_costs() -> None:
    snap = _make_snapshot(with_bible=True)
    draft = _make_draft()
    pkg = compile_production_package(snapshot=snap, draft=draft)
    assert isinstance(pkg, ProductionPackageV2)

    chunk1 = ShotPlanBatch(
        episode_number=1,
        shots=(
            _make_shot(scene_index=0, prop_state="intact on floor", interaction_mode="untouched"),
            _make_shot(scene_index=1, prop_state="handset lifted", interaction_mode="holding"),
        ),
    )
    chunk2 = ShotPlanBatch(
        episode_number=1,
        shots=(
            _make_shot(scene_index=2, prop_state="handset lifted", interaction_mode="holding"),
        ),
    )
    fake_llm = _FakeStructuredLLM(
        [chunk1, chunk2],
        in_tokens=200,
        out_tokens=300,
        latency_ms=50,
        cost_usd=Decimal("0.000000"),
    )
    director = VisualDirector(llm=fake_llm)
    res = director.direct_episode(
        workspace_id=snap.workspace_id,
        production_run_id=None,
        profile_name="gemini_free",
        snapshot=snap,
        draft=draft,
        package=pkg,
        use_cache=False,
    )

    # 3 beats -> 2 sequential chunks (size 2, then size 1) using caller profile_name
    assert res.chunks_executed == 2
    assert len(fake_llm.calls) == 2
    assert all(c["profile_name"] == "gemini_free" for c in fake_llm.calls)
    assert all(c["max_output_tokens"] is None for c in fake_llm.calls)
    assert res.total_input_tokens == 400
    assert res.total_output_tokens == 600
    assert res.total_latency_ms == 100
    assert res.total_cost_usd == Decimal("0.000000")
    assert res.semantic_repairs_used == 0

    # Chunk 2 prompt carries compact summary of preceding approved ShotPlans
    chunk2_prompt = fake_llm.calls[1]["user_prompt"]
    assert "cellar-line:ep001:s00:v1" in chunk2_prompt
    assert "cellar-line:ep001:s01:v1" in chunk2_prompt

    # Deterministic IDs, exact 1-to-1 coverage, VALID reports, APPROVED hash-bound records
    assert [s.scene_index for s in res.shot_plan_batch.shots] == [0, 1, 2]
    for idx, (shot, rep, appr) in enumerate(
        zip(res.shot_plan_batch.shots, res.validation_reports, res.approvals, strict=True)
    ):
        assert shot.shot_id == build_deterministic_shot_id(
            series_slug="cellar-line", episode_number=1, scene_index=idx
        )
        assert shot.script_beat_id == build_script_beat_id(episode_number=1, scene_index=idx)
        assert rep.status == "VALID"
        assert appr.approval_status == "APPROVED"
        assert appr.approved_plan_sha256 == shot.canonical_sha256()


def test_visual_director_bounded_repair_exhaustion_unresolved_and_quota_propagation() -> None:
    snap = _make_snapshot(with_bible=True)
    draft = _make_draft()
    pkg = compile_production_package(snapshot=snap, draft=draft)
    assert isinstance(pkg, ProductionPackageV2)

    # 1. Invalid wardrobe in chunk 1 -> triggers 1 bounded repair -> succeeds
    bad_chunk1 = ShotPlanBatch(
        episode_number=1,
        shots=(
            _make_shot(
                scene_index=0,
                prop_state="intact on floor",
                wardrobe="bright red evening dress",
            ),
            _make_shot(scene_index=1, prop_state="handset lifted", interaction_mode="holding"),
        ),
    )
    fixed_chunk1 = ShotPlanBatch(
        episode_number=1,
        shots=(
            _make_shot(scene_index=0, prop_state="intact on floor"),
            _make_shot(scene_index=1, prop_state="handset lifted", interaction_mode="holding"),
        ),
    )
    chunk2 = ShotPlanBatch(
        episode_number=1,
        shots=(
            _make_shot(scene_index=2, prop_state="handset lifted", interaction_mode="holding"),
        ),
    )
    fake_repair_llm = _FakeStructuredLLM([bad_chunk1, fixed_chunk1, chunk2])
    director = VisualDirector(llm=fake_repair_llm, max_semantic_repairs=1)
    res = director.direct_episode(
        workspace_id=snap.workspace_id,
        production_run_id=None,
        profile_name="gemini_free",
        snapshot=snap,
        draft=draft,
        package=pkg,
        use_cache=True,
    )
    assert res.semantic_repairs_used == 1
    assert len(fake_repair_llm.calls) == 3
    assert "WARDROBE_SIGNATURE_CONFLICT" in fake_repair_llm.calls[1]["user_prompt"]
    assert fake_repair_llm.calls[1]["use_cache"] is False

    # 2. Repair exhaustion -> raises ValidationGateError after exactly 1 initial + 1 repair call
    exhaust_llm = _FakeStructuredLLM([bad_chunk1, bad_chunk1])
    with pytest.raises(ValidationGateError, match="failed after bounded repair"):
        VisualDirector(llm=exhaust_llm, max_semantic_repairs=1).direct_episode(
            workspace_id=snap.workspace_id,
            production_run_id=None,
            profile_name="gemini_free",
            snapshot=snap,
            draft=draft,
            package=pkg,
        )
    assert len(exhaust_llm.calls) == 2

    # 3. UNRESOLVED validation (no visual continuity bible) fails closed without auto-approval
    no_bible_snap = _make_snapshot(with_bible=False)
    no_bible_pkg = compile_production_package(snapshot=no_bible_snap, draft=draft)
    assert isinstance(no_bible_pkg, ProductionPackageV2)
    unresolved_llm = _FakeStructuredLLM([fixed_chunk1])
    with pytest.raises(ValidationGateError, match="UNRESOLVED"):
        VisualDirector(llm=unresolved_llm).direct_episode(
            workspace_id=no_bible_snap.workspace_id,
            production_run_id=None,
            profile_name="gemini_free",
            snapshot=no_bible_snap,
            draft=draft,
            package=no_bible_pkg,
        )

    # 4. QuotaExceededError (HTTP 429) propagates immediately with zero retry loop
    quota_llm = _FakeStructuredLLM([QuotaExceededError("HTTP 429 rate limit")])
    with pytest.raises(QuotaExceededError, match="HTTP 429"):
        VisualDirector(llm=quota_llm).direct_episode(
            workspace_id=snap.workspace_id,
            production_run_id=None,
            profile_name="gemini_free",
            snapshot=snap,
            draft=draft,
            package=pkg,
        )
    assert len(quota_llm.calls) == 1


def test_v2_shot_plan_batch_contract_hashing_backcompat_and_v1_stability() -> None:
    snap = _make_snapshot(with_bible=True)
    draft = _make_draft()
    pkg_without = compile_production_package(snapshot=snap, draft=draft)
    assert isinstance(pkg_without, ProductionPackageV2)

    # Legacy V2 payload without shot_plan_batch still parses cleanly
    raw_legacy_v2 = pkg_without.model_dump(mode="json")
    raw_legacy_v2.pop("shot_plan_batch", None)
    parsed_legacy = parse_production_package(raw_legacy_v2)
    assert isinstance(parsed_legacy, ProductionPackageV2)
    assert parsed_legacy.shot_plan_batch is None

    # Adding valid ShotPlanBatch changes canonical_sha256() and round-trips cleanly
    batch = ShotPlanBatch(
        episode_number=1,
        shots=(
            _make_shot(scene_index=0, shot_id="cellar:ep1:s0:v1"),
            _make_shot(scene_index=1, prop_state="handset lifted", shot_id="cellar:ep1:s1:v1"),
            _make_shot(scene_index=2, prop_state="handset lifted", shot_id="cellar:ep1:s2:v1"),
        ),
    )
    enriched_dict = pkg_without.model_dump(mode="python")
    enriched_dict["shot_plan_batch"] = batch
    pkg_with = ProductionPackageV2.model_validate(enriched_dict)
    assert pkg_with.shot_plan_batch == batch
    assert pkg_with.canonical_sha256() != pkg_without.canonical_sha256()

    reparsed = parse_production_package(pkg_with.model_dump(mode="json"))
    assert isinstance(reparsed, ProductionPackageV2)
    assert reparsed.canonical_sha256() == pkg_with.canonical_sha256()

    # Incomplete scene coverage rejected by ProductionPackageV2 validator
    incomplete_batch = ShotPlanBatch(
        episode_number=1,
        shots=(_make_shot(scene_index=0, shot_id="cellar:ep1:s0:v1"),),
    )
    bad_dict = pkg_without.model_dump(mode="python")
    bad_dict["shot_plan_batch"] = incomplete_batch
    with pytest.raises(ValidationError, match="shot_plan_batch scene_index sequence"):
        ProductionPackageV2.model_validate(bad_dict)

    # V1 behavior & serialization unchanged (no shot_plan_batch field exists on V1)
    v1 = ProductionPackageV1(
        workspace_id=snap.workspace_id,
        channel_id=snap.channel_id,
        engine_type="FICTION",
        source_reference_id="v1:legacy",
        hook_text="Hook.",
        scenes=(SceneDirective(scene_index=0, narration_text="Line.", visual_prompt="Room."),),
        audio_mix=AudioMixDirective(voice_id="kokoro_af_heart"),
        publish_metadata=PublishMetadata(title="V1 Legacy"),
    )
    assert "shot_plan_batch" not in v1.model_dump(mode="json")
    assert len(v1.canonical_sha256()) == 64


def test_prompt_compiler_determinism_content_and_scene_planner_integration() -> None:
    snap = _make_snapshot(with_bible=True)
    draft = _make_draft()
    pkg_without = compile_production_package(snapshot=snap, draft=draft)
    assert isinstance(pkg_without, ProductionPackageV2)

    s0 = _make_shot(scene_index=0, shot_id="cellar:ep1:s0:v1")
    s1 = _make_shot(
        scene_index=1,
        prop_state="handset lifted",
        interaction_mode="holding",
        shot_id="cellar:ep1:s1:v1",
    )
    s2 = _make_shot(
        scene_index=2,
        prop_state="handset lifted",
        interaction_mode="holding",
        shot_id="cellar:ep1:s2:v1",
    )

    compiled_a = compile_shot_plan_visual_prompt(s0)
    compiled_b = compile_shot_plan_visual_prompt(s0)
    assert compiled_a == compiled_b
    assert "medium shot" in compiled_a
    assert "low angle" in compiled_a
    assert "Mara at left foreground beside bottom stair riser" in compiled_a
    assert "rotary_telephone at concrete floor beneath wooden staircase" in compiled_a
    assert "state=intact on floor" in compiled_a
    assert "rotary_telephone beneath wooden staircase (SCENE)" in compiled_a
    assert "Mara reaching_towards rotary_telephone (SCENE)" in compiled_a
    assert "Negative constraints (avoid): daylight, telephone on table" in compiled_a
    assert "location=abandoned_basement" in compiled_a
    # Empty transition_reason / reference_asset_ids are NOT fabricated on scene 0
    assert "transition:" not in compiled_a
    assert "references=[" not in compiled_a

    # ScenePlanner: V2 + ShotPlanBatch uses compiled prompts while keeping timing/speakers intact
    enriched = ProductionPackageV2.model_validate(
        {
            **pkg_without.model_dump(mode="python"),
            "shot_plan_batch": ShotPlanBatch(episode_number=1, shots=(s0, s1, s2)),
        }
    )
    planner = ScenePlanner()
    plan_with = planner.plan(enriched)
    plan_without = planner.plan(pkg_without)

    assert plan_with.scenes[0].visual_prompt == compiled_a
    assert plan_without.scenes[0].visual_prompt == draft.beats[0].visual_prompt
    assert [s.narration_text for s in plan_with.scenes] == [
        s.narration_text for s in plan_without.scenes
    ]
    assert [s.speaker for s in plan_with.scenes] == [s.speaker for s in plan_without.scenes]
    assert [s.min_duration_sec for s in plan_with.scenes] == [
        s.min_duration_sec for s in plan_without.scenes
    ]
    assert [s.transition_duration_sec for s in plan_with.scenes] == [
        s.transition_duration_sec for s in plan_without.scenes
    ]

    # ScenePlanner fails closed if someone forces a mismatched shot_plan_batch via model_copy
    corrupted = pkg_without.model_copy(
        update={"shot_plan_batch": ShotPlanBatch(episode_number=1, shots=(s0,))}
    )
    with pytest.raises(ValidationGateError, match="shot_plan_batch scene_index mapping"):
        planner.plan(corrupted)

    # V1 package continues using original visual prompt untouched
    v1 = ProductionPackageV1(
        workspace_id=snap.workspace_id,
        channel_id=snap.channel_id,
        engine_type="FICTION",
        source_reference_id="v1:planner",
        hook_text="Hook.",
        scenes=(SceneDirective(scene_index=0, narration_text="Line.", visual_prompt="Raw room"),),
        audio_mix=AudioMixDirective(voice_id="kokoro_af_heart"),
        publish_metadata=PublishMetadata(title="V1 Planner"),
    )
    assert planner.plan(v1).scenes[0].visual_prompt == "Raw room"


def test_fiction_engine_wires_visual_director_hash_cost_and_atomic_abort() -> None:
    snap = _make_snapshot(with_bible=True)
    draft = _make_draft()
    repo = InMemoryStoryBibleRepository()
    sid = repo.create_series_from_arc(
        workspace_id=snap.workspace_id,
        channel_id=snap.channel_id,
        arc=SeasonArcPlan(
            series_slug=snap.series_slug,
            series_title=snap.series_title,
            premise=snap.premise,
            tone_guide=snap.tone_guide,
            characters=tuple(snap.characters.values()),
            initial_facts=tuple(snap.facts.values()),
            episodes=tuple(snap.outlines.values()),
            narrator_tts_provider="voicestudio",
            narrator_tts_model="omnivoice",
            narrator_voice_profile_id="prof_narrator_01",
            visual_continuity=_basement_bible(),
            max_film_duration_sec=300,
        ),
    )

    chunk1 = ShotPlanBatch(
        episode_number=1,
        shots=(
            _make_shot(scene_index=0, prop_state="intact on floor"),
            _make_shot(scene_index=1, prop_state="handset lifted", interaction_mode="holding"),
        ),
    )
    chunk2 = ShotPlanBatch(
        episode_number=1,
        shots=(
            _make_shot(scene_index=2, prop_state="handset lifted", interaction_mode="holding"),
        ),
    )
    fake_llm = _FakeStructuredLLM(
        [draft, chunk1, chunk2],
        cost_usd=Decimal("0.000100"),
    )
    director = VisualDirector(llm=fake_llm)
    engine = FictionEngine(llm=fake_llm, repository=repo, visual_director=director)

    res = engine.generate_episode_package(
        workspace_id=snap.workspace_id,
        series_id=sid,
        episode_number=1,
        production_run_id=None,
        profile_name="gemini_free",
        use_cache=False,
    )
    assert isinstance(res.production_package, ProductionPackageV2)
    assert res.production_package.shot_plan_batch is not None
    # Package hash matches post-attachment canonical SHA-256
    assert res.production_package_sha256 == res.production_package.canonical_sha256()
    # Cost includes script draft + 2 VisualDirector chunks
    assert res.total_cost_usd == Decimal("0.000300")

    # Failure in VisualDirector must NOT commit Story Bible mutations
    failing_llm = _FakeStructuredLLM([draft, QuotaExceededError("HTTP 429")])
    repo2 = InMemoryStoryBibleRepository()
    sid2 = repo2.create_series_from_arc(
        workspace_id=snap.workspace_id,
        channel_id=snap.channel_id,
        arc=SeasonArcPlan(
            series_slug=snap.series_slug,
            series_title=snap.series_title,
            premise=snap.premise,
            tone_guide=snap.tone_guide,
            characters=tuple(snap.characters.values()),
            initial_facts=tuple(snap.facts.values()),
            episodes=tuple(snap.outlines.values()),
            narrator_tts_provider="voicestudio",
            narrator_tts_model="omnivoice",
            narrator_voice_profile_id="prof_narrator_01",
            visual_continuity=_basement_bible(),
            max_film_duration_sec=300,
        ),
    )
    engine2 = FictionEngine(
        llm=failing_llm,
        repository=repo2,
        visual_director=VisualDirector(llm=failing_llm),
    )
    with pytest.raises(QuotaExceededError):
        engine2.generate_episode_package(
            workspace_id=snap.workspace_id,
            series_id=sid2,
            episode_number=1,
            production_run_id=None,
            profile_name="gemini_free",
            use_cache=False,
        )
    state = repo2._series[(snap.workspace_id, sid2)]
    assert 1 not in state.episode_packages


def test_platform_container_wires_visual_director_and_free_gemini_profile(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    registry = ModelProfileRegistry.from_yaml(repo_root / "config" / "model_profiles.yaml")
    gemini_free = registry.get("gemini_free")
    assert gemini_free.is_paid_tier is False
    assert gemini_free.fallback_profiles == ()
    assert [p.profile_name for p in registry.resolve_chain("gemini_free")] == ["gemini_free"]

    engine = create_engine("sqlite:///:memory:")
    sf = sessionmaker(bind=engine)
    settings = PlatformSettings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="development",
        database_url="postgresql+psycopg://user:testpass@127.0.0.1:5432/media_test",
        storage_backend="local",
        local_storage_dir=tmp_path / "store",
        scratch_dir=tmp_path / "scratch",
        model_cache_dir=tmp_path / "cache",
        allow_paid_inference=False,
        daily_budget_usd=Decimal("0.00"),
        per_job_max_cost_usd=Decimal("0.00"),
    )
    container = PlatformContainer.from_settings(
        settings=settings,
        session_factory=sf,
        model_registry=registry,
        include_mock_provider=True,
    )
    assert isinstance(container.visual_director, VisualDirector)
    assert container.fiction_engine.visual_director is container.visual_director
    assert container.visual_director._llm is container.llm_service
    assert json.dumps(container.settings.allow_paid_inference) == "false"
