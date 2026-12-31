"""Unit tests for Commit 4A.2: deterministic compatible visual reference selection."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Any

from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts import (
    AudioMixDirective,
    CameraComposition,
    CharacterBlocking,
    NarratorVoiceConfig,
    ProductionPackageV2,
    PropPlacement,
    PropStateSnapshot,
    PublishMetadata,
    SceneContinuityMetadata,
    SceneDirectiveV2,
    ShotContinuityRef,
    ShotPlan,
    ShotPlanBatch,
    ShotVisualConstraints,
    VisualContinuitySpec,
)
from media_platform.ports.media import SceneVisualResult, VisualReferenceCandidate
from media_platform.production import (
    MediaProductionPipeline,
    PlannedScene,
    ScenePlanner,
    VisualAssetValidator,
    evaluate_reference_compatibility,
    select_compatible_visual_reference,
)
from media_platform.production.visual_validation import (
    SceneVisualValidationReport,
    VisualValidationSummary,
)


def _write_png(path: Path, tag: str) -> tuple[Path, str]:
    data = b"\x89PNG\r\n\x1a\n" + tag.encode() * 40
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path, hashlib.sha256(data).hexdigest()


class _PassThroughValidator(VisualAssetValidator):
    """Zero-ffprobe validator double for unit-testing pipeline reference gating."""

    def validate_scene_assets(self, **kwargs: Any) -> VisualValidationSummary:
        vlist = kwargs["visual_results"]
        reps = tuple(
            SceneVisualValidationReport(
                scene_index=v.scene_index,
                media_type=v.media_type,
                source_provider=v.source_provider,
                width=v.width,
                height=v.height,
                frames_sampled=1,
                color_std=20.0,
                horizontal_flat_ratio=0.1,
                horizontal_edge_energy=10.0,
                semantic_relevance_score=0.9,
                relevance_evidence_source="prompt_echo_only",
                pixel_semantics_verified=False,
                passed=True,
            )
            for v in vlist
        )
        return VisualValidationSummary(
            passed=True,
            allow_placeholder_visuals=True,
            require_video_footage=False,
            scene_reports=reps,
        )


def _target_scene(
    *,
    scene_index: int = 2,
    location_id: str = "abandoned_basement",
    environment_type: str = "interior",
    time_of_day: str = "night",
    wardrobe: str = "damp charcoal raincoat",
    prop_state: str = "handset lifted",
) -> PlannedScene:
    prev_ref_scene = 0 if scene_index > 0 else None
    shot = ShotPlan(
        shot_id=f"cellar:ep002:s{scene_index:02d}:v1",
        episode_number=2,
        scene_index=scene_index,
        plan_version=1,
        script_beat_id=f"ep002_beat_{scene_index:02d}",
        narration_excerpt="Mara examines the lifted handset inside the dark basement.",
        dramatic_purpose="Inspect the handset cord for clues.",
        required_visual_evidence="Mara in charcoal raincoat holding lifted rotary handset",
        environment_layout="Concrete basement with wooden staircase.",
        character_blocking=(
            CharacterBlocking(
                character_id="Mara",
                position_in_scene="beside wooden stairs",
                body_orientation="facing alcove",
                gaze_direction="looking at handset",
                pose="kneeling",
                physical_action="holding rotary handset up to flashlight",
                interacting_with_props=("rotary_telephone",),
                wardrobe_anchor=wardrobe,
            ),
        ),
        prop_placements=(
            PropPlacement(
                prop_id="rotary_telephone",
                spatial_location="in Mara's hand",
                state=prop_state,
                interaction_mode="held",
            ),
        ),
        camera=CameraComposition(
            shot_size="medium",
            camera_angle="eye_level",
            camera_position="two meters right of stairs",
            subject_framing="Mara center-left",
            midground="Mara holding rotary handset",
            focus_hierarchy="sharp on handset",
        ),
        constraints=ShotVisualConstraints(
            required_visible_details=("rotary telephone", "wooden staircase"),
            lighting_requirements="cold handheld LED flashlight beam in night cellar",
        ),
        continuity=ShotContinuityRef(
            location_id=location_id,
            environment_type=environment_type,  # type: ignore[arg-type]
            time_of_day=time_of_day,  # type: ignore[arg-type]
            previous_reference_scene=prev_ref_scene,
        ),
    )
    return PlannedScene(
        scene_index=scene_index,
        speaker="NARRATOR",
        narration_text="Mara examines the lifted handset inside the dark basement.",
        visual_prompt="Compiled prompt",
        camera_motion="zoom_in",
        transition_in="fade",
        min_duration_sec=4.0,
        transition_duration_sec=0.35,
        continuity=SceneContinuityMetadata(
            location_id=location_id,
            environment_type=environment_type,  # type: ignore[arg-type]
            time_of_day=time_of_day,  # type: ignore[arg-type]
            characters_present=("Mara",),
            prop_states=(
                PropStateSnapshot(
                    prop_id="rotary_telephone",
                    description="dusty black rotary telephone",
                    location_id=location_id,
                    state=prop_state,
                    holder="Mara",
                ),
            ),
            reference_scene_index=prev_ref_scene,
        ),
        shot_plan=shot,
    )


def _cand(
    path: Path,
    sha: str,
    *,
    ref_id: str,
    recency_rank: int = 100,
    location_id: str = "abandoned_basement",
    environment_type: str = "interior",
    time_of_day: str = "night",
    lighting_summary: str = "cold handheld LED flashlight beam",
    wardrobe: str = "damp charcoal raincoat",
    prop_state: str = "handset lifted",
) -> VisualReferenceCandidate:
    return VisualReferenceCandidate(
        reference_id=ref_id,
        source_kind="current_episode_scene",
        image_path=path,
        sha256_hash=sha,
        scene_index=0,
        location_id=location_id,
        environment_type=environment_type,
        time_of_day=time_of_day,
        lighting_summary=lighting_summary,
        characters_present=("Mara",),
        wardrobe_anchors={"Mara": wardrobe},
        prop_states={"rotary_telephone": prop_state},
        recency_rank=recency_rank,
    )


def test_reference_selector_prefers_most_recent_compatible_and_rejects_mismatches(
    tmp_path: Path,
) -> None:
    target = _target_scene()
    p_old, s_old = _write_png(tmp_path / "old.png", "old")
    p_recent, s_recent = _write_png(tmp_path / "recent.png", "recent")
    p_bad_loc, s_bad_loc = _write_png(tmp_path / "bad_loc.png", "bad_loc")
    p_bad_time, s_bad_time = _write_png(tmp_path / "bad_time.png", "bad_time")
    p_bad_wardrobe, s_bad_wardrobe = _write_png(tmp_path / "bad_wardrobe.png", "bad_wardrobe")
    p_bad_prop, s_bad_prop = _write_png(tmp_path / "bad_prop.png", "bad_prop")
    p_corrupt, _ = _write_png(tmp_path / "corrupt.png", "corrupt")

    candidates = (
        _cand(p_old, s_old, ref_id="scene:0", recency_rank=1_000_000),
        _cand(p_recent, s_recent, ref_id="scene:1", recency_rank=1_000_001),
        _cand(
            p_bad_loc, s_bad_loc, ref_id="bad_loc", recency_rank=1_000_002, location_id="front_yard"
        ),
        _cand(p_bad_time, s_bad_time, ref_id="bad_time", recency_rank=1_000_003, time_of_day="day"),
        _cand(
            p_bad_wardrobe,
            s_bad_wardrobe,
            ref_id="bad_wardrobe",
            recency_rank=1_000_004,
            wardrobe="bright red evening gown",
        ),
        _cand(
            p_bad_prop,
            s_bad_prop,
            ref_id="bad_prop",
            recency_rank=1_000_005,
            prop_state="smashed and destroyed",
        ),
        _cand(tmp_path / "missing.png", s_old, ref_id="missing_file", recency_rank=1_000_006),
        _cand(p_corrupt, "f" * 64, ref_id="corrupt_hash", recency_rank=1_000_007),
    )

    decision = select_compatible_visual_reference(
        target_scene=target,
        candidates=candidates,
        adapter_supports_reference=True,
    )
    assert decision.selected is not None
    assert decision.selected.reference_id == "scene:1"
    assert decision.rejected_candidates["bad_loc"] == "location_mismatch"
    assert decision.rejected_candidates["bad_time"] == "time_of_day_mismatch"
    assert decision.rejected_candidates["bad_wardrobe"] == "wardrobe_conflict:mara"
    assert decision.rejected_candidates["bad_prop"] == "prop_state_conflict:rotary_telephone"
    assert decision.rejected_candidates["missing_file"] == "missing_asset_file"
    assert decision.rejected_candidates["corrupt_hash"] == "corrupt_sha256"

    # Adapter without reference support receives None immediately
    no_support = select_compatible_visual_reference(
        target_scene=target,
        candidates=candidates,
        adapter_supports_reference=False,
    )
    assert no_support.selected is None
    assert no_support.reason == "adapter_does_not_support_reference_conditioning"

    # Incompatible lighting rejected explicitly
    ok_light, _, light_reason = evaluate_reference_compatibility(
        target_scene=target,
        candidate=_cand(
            p_recent,
            s_recent,
            ref_id="daylight_lit",
            lighting_summary="bright daylight midday sun",
        ),
    )
    assert ok_light is False
    assert light_reason == "lighting_mismatch"


def test_pipeline_never_passes_reference_to_unsupported_adapter_and_works_without_match(
    tmp_path: Path,
) -> None:
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    s0 = _target_scene(scene_index=0).shot_plan
    assert s0 is not None
    pkg = ProductionPackageV2(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="cellar:ep-002",
        hook_text="The handset hummed.",
        scenes=(
            SceneDirectiveV2(
                scene_index=0,
                narration_text="Mara inspects the handset.",
                visual_prompt="Basement scene",
                min_duration_sec=2.5,
            ),
        ),
        audio_mix=AudioMixDirective(voice_id="prof_01"),
        narrator=NarratorVoiceConfig(tts_provider="voicestudio", voice_profile_id="prof_01"),
        visual_continuity=VisualContinuitySpec(
            primary_location_id="abandoned_basement",
            primary_location_description="Concrete basement",
            environment_type="interior",
            time_of_day="night",
            lighting_palette="deep charcoal",
            color_grade="noir",
            cinematic_style_anchor="thriller",
        ),
        shot_plan_batch=ShotPlanBatch(episode_number=2, shots=(s0,)),
        publish_metadata=PublishMetadata(title="Ref Test"),
    )
    plan = ScenePlanner().plan(pkg)

    class _NoRefAdapter:
        def __init__(self) -> None:
            self.called = 0

        def generate_scene_visual(
            self,
            *,
            scene_index: int,
            visual_prompt: str,
            width: int,
            height: int,
            output_path: Path,
            narration_text: str = "",
            camera_motion: str = "static",
            target_duration_sec: float = 4.0,
            scene_context: str = "",
        ) -> SceneVisualResult:
            _ = (visual_prompt, narration_text, camera_motion, target_duration_sec, scene_context)
            self.called += 1
            path, sha = _write_png(output_path, f"noref_{scene_index}")
            return SceneVisualResult(
                scene_index=scene_index,
                image_path=path,
                media_type="image",
                width=width,
                height=height,
                sha256_hash=sha,
                source_provider="custom_no_ref",
                model_id="v1",
                params_hash="a" * 64,
                is_placeholder=True,
            )

    store = LocalObjectStorageAdapter(root_dir=tmp_path / "store")
    store.ensure_bucket()
    no_ref_adapter = _NoRefAdapter()
    pipe = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=no_ref_adapter,
        bgm=SyntheticBGMAdapter(),
        storage=store,
        visual_validator=_PassThroughValidator(),
        allow_placeholder_visuals=True,
    )
    p_cand, s_cand = _write_png(tmp_path / "cand.png", "cand")
    vis, *_ = pipe._generate_and_review_scene_visual(
        plan=plan,
        scene=plan.scenes[0],
        clip_dur=3.0,
        resolved_work=tmp_path / "work",
        ws_id=ws_id,
        production_run_id=uuid.uuid4(),
        prior_scene_paths=[],
        supports_ref_img=False,
        cancellation_token=None,
        reference_candidates=(_cand(p_cand, s_cand, ref_id="prior_ep"),),
    )
    assert no_ref_adapter.called == 1
    assert vis.asset_path.is_file()

    # Adapter WITH reference_image_path receives compatible reference, or None when incompatible
    class _RefCapableAdapter:
        def __init__(self) -> None:
            self.received_refs: list[Path | None] = []

        def generate_scene_visual(
            self,
            *,
            scene_index: int,
            visual_prompt: str,
            width: int,
            height: int,
            output_path: Path,
            narration_text: str = "",
            camera_motion: str = "static",
            target_duration_sec: float = 4.0,
            scene_context: str = "",
            reference_image_path: Path | None = None,
        ) -> SceneVisualResult:
            _ = (visual_prompt, narration_text, camera_motion, target_duration_sec, scene_context)
            self.received_refs.append(reference_image_path)
            path, sha = _write_png(output_path, f"ref_{scene_index}_{len(self.received_refs)}")
            return SceneVisualResult(
                scene_index=scene_index,
                image_path=path,
                media_type="image",
                width=width,
                height=height,
                sha256_hash=sha,
                source_provider="custom_ref",
                model_id="v1",
                params_hash="b" * 64,
                is_placeholder=True,
            )

    ref_adapter = _RefCapableAdapter()
    pipe_ref = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=ref_adapter,
        bgm=SyntheticBGMAdapter(),
        storage=store,
        visual_validator=_PassThroughValidator(),
        allow_placeholder_visuals=True,
    )
    pipe_ref._generate_and_review_scene_visual(
        plan=plan,
        scene=plan.scenes[0],
        clip_dur=3.0,
        resolved_work=tmp_path / "work_ok",
        ws_id=ws_id,
        production_run_id=uuid.uuid4(),
        prior_scene_paths=[],
        supports_ref_img=True,
        cancellation_token=None,
        reference_candidates=(_cand(p_cand, s_cand, ref_id="compat_ref"),),
    )
    pipe_ref._generate_and_review_scene_visual(
        plan=plan,
        scene=plan.scenes[0],
        clip_dur=3.0,
        resolved_work=tmp_path / "work_none",
        ws_id=ws_id,
        production_run_id=uuid.uuid4(),
        prior_scene_paths=[],
        supports_ref_img=True,
        cancellation_token=None,
        reference_candidates=(_cand(p_cand, s_cand, ref_id="wrong_loc", location_id="rooftop"),),
    )
    assert ref_adapter.received_refs[0] == p_cand
    assert ref_adapter.received_refs[1] is None
