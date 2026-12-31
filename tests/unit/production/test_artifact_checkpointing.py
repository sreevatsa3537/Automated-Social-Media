"""Unit tests for checkpoint fingerprints, model-identity invalidation, and resumption."""

from __future__ import annotations

import hashlib
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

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
    PublishMetadata,
    SceneDirectiveV2,
    ShotContinuityRef,
    ShotPlan,
    ShotPlanBatch,
    ShotVisualConstraints,
    ShotVisualQAResult,
    VisualContinuitySpec,
    VisualQACheckResult,
)
from media_platform.control.checkpoints import InMemoryProductionCheckpointStore
from media_platform.ports.media import SceneVisualResult
from media_platform.ports.storage import build_content_addressed_key
from media_platform.production import (
    MediaProductionPipeline,
    ScenePlanner,
    VisualAssetValidator,
    compute_alignment_fingerprint,
    compute_audio_mix_fingerprint,
    compute_bgm_fingerprint,
    compute_final_render_fingerprint,
    compute_tts_fingerprint,
    compute_visual_fingerprint,
    compute_visual_qa_fingerprint,
    extract_aligner_identity,
    extract_bgm_provider_identity,
    extract_renderer_identity,
    extract_tts_provider_identity,
    extract_visual_provider_identity,
    extract_visual_qa_reviewer_identity,
)
from media_platform.production.visual_validation import (
    SceneVisualValidationReport,
    VisualValidationSummary,
)


class _PassThroughValidator(VisualAssetValidator):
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


def _make_shot(scene_index: int, *, narration: str = "Mara kneels by the stairs.") -> ShotPlan:
    return ShotPlan(
        shot_id=f"cellar:ep001:s{scene_index:02d}:v1",
        episode_number=1,
        scene_index=scene_index,
        plan_version=1,
        script_beat_id=f"ep001_beat_{scene_index:02d}",
        narration_excerpt=narration,
        dramatic_purpose="Inspect the phone beneath the stairs.",
        required_visual_evidence="Mara beside stairs with rotary phone",
        environment_layout="Concrete basement with wooden staircase.",
        character_blocking=(
            CharacterBlocking(
                character_id="Mara",
                position_in_scene="left foreground",
                body_orientation="angled toward stairs",
                gaze_direction="down at phone",
                pose="kneeling",
                physical_action="reaching beneath stairs",
                interacting_with_props=("rotary_telephone",),
                wardrobe_anchor="damp charcoal raincoat",
            ),
        ),
        prop_placements=(
            PropPlacement(
                prop_id="rotary_telephone",
                spatial_location="floor beneath stairs",
                state="intact on floor",
                interaction_mode="reaching",
            ),
        ),
        camera=CameraComposition(
            shot_size="medium",
            camera_angle="low_angle",
            camera_position="two meters right of stairs",
            subject_framing="Mara left third",
            midground="Mara reaching toward phone",
            focus_hierarchy="sharp on phone",
        ),
        constraints=ShotVisualConstraints(
            required_visible_details=("wooden staircase", "rotary telephone"),
            lighting_requirements="cold flashlight beam",
        ),
        continuity=ShotContinuityRef(
            location_id="abandoned_basement",
            environment_type="interior",
            time_of_day="night",
            previous_reference_scene=0 if scene_index > 0 else None,
        ),
    )


def test_canonical_fingerprints_change_on_any_material_upstream_mutation() -> None:
    tts_a = compute_tts_fingerprint(
        narration_text="Line one.",
        voice_id="prof_1",
        voice_config=None,
        provider_name="VoiceStudio",
    )
    tts_b = compute_tts_fingerprint(
        narration_text="Line one!",
        voice_id="prof_1",
        voice_config=None,
        provider_name="VoiceStudio",
    )
    assert tts_a != tts_b

    al_a = compute_alignment_fingerprint(
        audio_sha256="a" * 64, transcript_text="Line", aligner_name="Whisper"
    )
    al_b = compute_alignment_fingerprint(
        audio_sha256="b" * 64, transcript_text="Line", aligner_name="Whisper"
    )
    assert al_a != al_b

    vis_a = compute_visual_fingerprint(
        compiled_prompt="prompt",
        shot_plan_sha256="a" * 64,
        reference_image_sha256s=("1" * 64,),
        provider_name="sd_cpp",
        width=1080,
        height=1920,
        target_duration_sec=4.0,
        camera_motion="zoom_in",
    )
    vis_b = compute_visual_fingerprint(
        compiled_prompt="prompt",
        shot_plan_sha256="a" * 64,
        reference_image_sha256s=("2" * 64,),
        provider_name="sd_cpp",
        width=1080,
        height=1920,
        target_duration_sec=4.0,
        camera_motion="zoom_in",
    )
    assert vis_a != vis_b

    vqa_a = compute_visual_qa_fingerprint(
        visual_sha256="a" * 64,
        shot_plan_sha256="b" * 64,
        narration_text="Line",
        reviewer_provider="Gemini",
        reviewer_profile="gemini_free",
    )
    vqa_b = compute_visual_qa_fingerprint(
        visual_sha256="c" * 64,
        shot_plan_sha256="b" * 64,
        narration_text="Line",
        reviewer_provider="Gemini",
        reviewer_profile="gemini_free",
    )
    assert vqa_a != vqa_b

    mix_a = compute_audio_mix_fingerprint(
        voice_master_sha256="a" * 64,
        bgm_sha256="b" * 64,
        duration_sec=10.0,
        target_lufs=-14.0,
        bgm_volume=0.10,
    )
    mix_b = compute_audio_mix_fingerprint(
        voice_master_sha256="a" * 64,
        bgm_sha256="b" * 64,
        duration_sec=10.0,
        target_lufs=-16.0,
        bgm_volume=0.10,
    )
    assert mix_a != mix_b

    ren_a = compute_final_render_fingerprint(
        scene_asset_sha256s=("a" * 64,),
        scene_media_types=("image",),
        clip_durations=(4.0,),
        transition_durations=(0.0,),
        xfade_offsets=(),
        mixed_audio_sha256="b" * 64,
        subtitles_ass_sha256="c" * 64,
        width=1080,
        height=1920,
        fps=30,
        prefer_qsv=True,
        ffmpeg_version="ffmpeg 7.1",
    )
    ren_b = compute_final_render_fingerprint(
        scene_asset_sha256s=("a" * 64,),
        scene_media_types=("image",),
        clip_durations=(4.0,),
        transition_durations=(0.0,),
        xfade_offsets=(),
        mixed_audio_sha256="b" * 64,
        subtitles_ass_sha256="d" * 64,
        width=1080,
        height=1920,
        fps=30,
        prefer_qsv=True,
        ffmpeg_version="ffmpeg 7.1",
    )
    assert ren_a != ren_b


def test_stage4_model_identity_weights_and_config_changes_invalidate_checkpoints(
    tmp_path: Path,
) -> None:
    # 1. TTS: changing model weight bytes or speed invalidates fingerprint; identical stays same
    tts_weights = tmp_path / "kokoro.onnx"
    tts_weights.write_bytes(b"weights-v1")
    tts_v1 = SimpleNamespace(_model="omnivoice", _speed=0.94, _model_path=tts_weights)
    fp_tts_1 = compute_tts_fingerprint(
        narration_text="Hello",
        voice_id="v1",
        voice_config=None,
        provider_name="Kokoro",
        provider_identity=extract_tts_provider_identity(tts_v1),
    )
    fp_tts_1_repeat = compute_tts_fingerprint(
        narration_text="Hello",
        voice_id="v1",
        voice_config=None,
        provider_name="Kokoro",
        provider_identity=extract_tts_provider_identity(tts_v1),
    )
    assert fp_tts_1 == fp_tts_1_repeat

    tts_weights.write_bytes(b"weights-v2-retrained")
    fp_tts_weights_changed = compute_tts_fingerprint(
        narration_text="Hello",
        voice_id="v1",
        voice_config=None,
        provider_name="Kokoro",
        provider_identity=extract_tts_provider_identity(tts_v1),
    )
    assert fp_tts_weights_changed != fp_tts_1

    tts_speed_changed = SimpleNamespace(_model="omnivoice", _speed=1.05, _model_path=tts_weights)
    assert (
        compute_tts_fingerprint(
            narration_text="Hello",
            voice_id="v1",
            voice_config=None,
            provider_name="Kokoro",
            provider_identity=extract_tts_provider_identity(tts_speed_changed),
        )
        != fp_tts_weights_changed
    )

    # 2. Aligner: changing model_size or compute_type invalidates fingerprint
    al1 = SimpleNamespace(_model_size="base.en", _compute_type="int8")
    al2 = SimpleNamespace(_model_size="small.en", _compute_type="int8")
    assert compute_alignment_fingerprint(
        audio_sha256="a" * 64,
        transcript_text="Hello",
        aligner_name="FasterWhisper",
        provider_identity=extract_aligner_identity(al1),
    ) != compute_alignment_fingerprint(
        audio_sha256="a" * 64,
        transcript_text="Hello",
        aligner_name="FasterWhisper",
        provider_identity=extract_aligner_identity(al2),
    )

    # 3. Visuals: changing steps, cfg_scale, or weight file invalidates fingerprint
    sd_model = tmp_path / "dreamshaper.gguf"
    sd_model.write_bytes(b"sd-v1")
    v_a = SimpleNamespace(_model_path=sd_model, _steps=12, _cfg_scale=5.0)
    fp_v_a = compute_visual_fingerprint(
        compiled_prompt="dark cellar",
        shot_plan_sha256="a" * 64,
        reference_image_sha256s=(),
        provider_name="StableDiffusionCppAdapter",
        provider_identity=extract_visual_provider_identity(v_a),
        width=576,
        height=1024,
        target_duration_sec=4.0,
        camera_motion="static",
    )
    v_b = SimpleNamespace(_model_path=sd_model, _steps=20, _cfg_scale=5.0)
    assert (
        compute_visual_fingerprint(
            compiled_prompt="dark cellar",
            shot_plan_sha256="a" * 64,
            reference_image_sha256s=(),
            provider_name="StableDiffusionCppAdapter",
            provider_identity=extract_visual_provider_identity(v_b),
            width=576,
            height=1024,
            target_duration_sec=4.0,
            camera_motion="static",
        )
        != fp_v_a
    )

    # 4. Visual QA: changing resolved model_name or contract_version invalidates fingerprint
    rev_a = SimpleNamespace(
        profile_name="gemini_free",
        _validated_profile=SimpleNamespace(
            provider="gemini", model_name="gemini-2.5-flash", temperature=0.2
        ),
    )
    rev_b = SimpleNamespace(
        profile_name="gemini_free",
        _validated_profile=SimpleNamespace(
            provider="gemini", model_name="gemini-2.5-flash-lite", temperature=0.2
        ),
    )
    assert compute_visual_qa_fingerprint(
        visual_sha256="a" * 64,
        shot_plan_sha256="b" * 64,
        narration_text="Line",
        reviewer_provider="GeminiShotPlanVisualQAReviewer",
        reviewer_profile="gemini_free",
        reviewer_identity=extract_visual_qa_reviewer_identity(rev_a),
    ) != compute_visual_qa_fingerprint(
        visual_sha256="a" * 64,
        shot_plan_sha256="b" * 64,
        narration_text="Line",
        reviewer_provider="GeminiShotPlanVisualQAReviewer",
        reviewer_profile="gemini_free",
        reviewer_identity=extract_visual_qa_reviewer_identity(rev_b),
    )

    # 5. BGM & Renderer config identity changes invalidate fingerprints
    bgm_a = SimpleNamespace(model_id="synth-v1", model_version="1.0")
    bgm_b = SimpleNamespace(model_id="synth-v2", model_version="2.0")
    assert compute_bgm_fingerprint(
        mood="dark_tension",
        duration_sec=10.0,
        provider_name="BGM",
        provider_identity=extract_bgm_provider_identity(bgm_a),
    ) != compute_bgm_fingerprint(
        mood="dark_tension",
        duration_sec=10.0,
        provider_name="BGM",
        provider_identity=extract_bgm_provider_identity(bgm_b),
    )

    ren_obj_a = SimpleNamespace(_ffmpeg_bin="ffmpeg", _crf=18, _preset="medium")
    ren_obj_b = SimpleNamespace(_ffmpeg_bin="ffmpeg", _crf=23, _preset="fast")
    assert compute_final_render_fingerprint(
        scene_asset_sha256s=("a" * 64,),
        scene_media_types=("image",),
        clip_durations=(4.0,),
        transition_durations=(0.0,),
        xfade_offsets=(),
        mixed_audio_sha256="b" * 64,
        subtitles_ass_sha256="c" * 64,
        width=1080,
        height=1920,
        fps=30,
        prefer_qsv=False,
        ffmpeg_version="ffmpeg 7.1",
        renderer_identity=extract_renderer_identity(ren_obj_a),
    ) != compute_final_render_fingerprint(
        scene_asset_sha256s=("a" * 64,),
        scene_media_types=("image",),
        clip_durations=(4.0,),
        transition_durations=(0.0,),
        xfade_offsets=(),
        mixed_audio_sha256="b" * 64,
        subtitles_ass_sha256="c" * 64,
        width=1080,
        height=1920,
        fps=30,
        prefer_qsv=False,
        ffmpeg_version="ffmpeg 7.1",
        renderer_identity=extract_renderer_identity(ren_obj_b),
    )


def test_checkpoint_store_workspace_isolation_corruption_and_qa_verified_guard(
    tmp_path: Path,
) -> None:
    store = LocalObjectStorageAdapter(root_dir=tmp_path / "store")
    store.ensure_bucket()
    ckpt = InMemoryProductionCheckpointStore(storage=store)

    ws1, ws2 = uuid.uuid4(), uuid.uuid4()
    run1 = uuid.uuid4()
    src = tmp_path / "scene0.png"
    data = b"\x89PNG\r\n\x1a\n" + b"Z" * 128
    src.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    key = build_content_addressed_key(
        workspace_id=ws1, artifact_type="scene_visual", sha256_hash=sha, extension="png"
    )
    ref = store.upload_file_verified(src, key, content_type="image/png")
    fp = "1" * 64

    ckpt.save_checkpoint(
        workspace_id=ws1,
        production_run_id=run1,
        stage="scene_visual",
        step_fingerprint=fp,
        artifact_id=uuid.uuid4(),
        artifact_type="scene_visual",
        artifact_ref=ref,
        qa_verified=False,
    )
    assert (
        ckpt.restore_checkpoint(
            workspace_id=ws1,
            production_run_id=run1,
            stage="scene_visual",
            step_fingerprint=fp,
            expected_artifact_type="scene_visual",
            destination_path=tmp_path / "out_unverified.png",
            require_qa_verified=True,
        )
        is None
    )

    ckpt.save_checkpoint(
        workspace_id=ws1,
        production_run_id=run1,
        stage="scene_visual",
        step_fingerprint=fp,
        artifact_id=uuid.uuid4(),
        artifact_type="scene_visual",
        artifact_ref=ref,
        qa_verified=True,
    )
    assert (
        ckpt.restore_checkpoint(
            workspace_id=ws2,
            production_run_id=run1,
            stage="scene_visual",
            step_fingerprint=fp,
            expected_artifact_type="scene_visual",
            destination_path=tmp_path / "out_ws2.png",
            require_qa_verified=True,
        )
        is None
    )
    restored = ckpt.restore_checkpoint(
        workspace_id=ws1,
        production_run_id=run1,
        stage="scene_visual",
        step_fingerprint=fp,
        expected_artifact_type="scene_visual",
        destination_path=tmp_path / "out_ok.png",
        require_qa_verified=True,
    )
    assert restored is not None
    assert restored.local_path.read_bytes() == data

    stored_pngs = list((tmp_path / "store").rglob(f"*{sha}.png"))
    assert len(stored_pngs) == 1
    stored_pngs[0].write_bytes(b"TAMPERED_BYTES")
    assert (
        ckpt.restore_checkpoint(
            workspace_id=ws1,
            production_run_id=run1,
            stage="scene_visual",
            step_fingerprint=fp,
            expected_artifact_type="scene_visual",
            destination_path=tmp_path / "out_corrupt.png",
            require_qa_verified=True,
        )
        is None
    )


def test_pipeline_resumes_after_scratch_deletion_and_skips_completed_visual_and_qa_calls(
    tmp_path: Path,
) -> None:
    ws_id, ch_id, run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    s0, s1 = _make_shot(0), _make_shot(1)
    pkg = ProductionPackageV2(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="cellar:ep-001",
        hook_text="The phone rang.",
        scenes=(
            SceneDirectiveV2(
                scene_index=0,
                narration_text="Mara kneels beside the stairs.",
                visual_prompt="Base 0",
                min_duration_sec=2.5,
            ),
            SceneDirectiveV2(
                scene_index=1,
                narration_text="Mara reaches for the telephone.",
                visual_prompt="Base 1",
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
        shot_plan_batch=ShotPlanBatch(episode_number=1, shots=(s0, s1)),
        publish_metadata=PublishMetadata(title="Resume Test"),
    )
    plan = ScenePlanner().plan(pkg)

    class _CountingVisualGen:
        def __init__(self, *, fail_scene_1_once: bool = True) -> None:
            self.calls: dict[int, int] = {0: 0, 1: 0}
            self._fail_once = fail_scene_1_once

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
            self.calls[scene_index] += 1
            if scene_index == 1 and self._fail_once:
                self._fail_once = False
                raise RuntimeError("simulated_crash_on_scene_1")
            data = (
                b"\x89PNG\r\n\x1a\n"
                + f"scene_{scene_index}_{self.calls[scene_index]}".encode() * 40
            )
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(data)
            return SceneVisualResult(
                scene_index=scene_index,
                image_path=output_path,
                media_type="image",
                width=width,
                height=height,
                sha256_hash=hashlib.sha256(data).hexdigest(),
                source_provider="counting_vis",
                model_id="v1",
                params_hash="a" * 64,
                is_placeholder=True,
            )

    class _CountingReviewer:
        profile_name = "gemini_free"

        def __init__(self) -> None:
            self.calls: dict[int, int] = {0: 0, 1: 0}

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
            _ = (
                narration_text,
                workspace_id,
                production_run_id,
                continuity_summary,
                cancellation_check,
            )
            self.calls[visual.scene_index] += 1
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
                        observed_visual_evidence="Visible in frame",
                        status="PASS",
                        confidence=0.95,
                        explanation="Matches shot plan",
                    ),
                ),
                summary="PASS",
                human_review_required=True,
            )

    store = LocalObjectStorageAdapter(root_dir=tmp_path / "store")
    store.ensure_bucket()
    ckpt = InMemoryProductionCheckpointStore(storage=store)
    vis_gen = _CountingVisualGen(fail_scene_1_once=True)
    reviewer = _CountingReviewer()
    pipe = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=vis_gen,
        bgm=SyntheticBGMAdapter(),
        storage=store,
        visual_validator=_PassThroughValidator(),
        shot_plan_qa_reviewer=reviewer,
        checkpoint_store=ckpt,
        allow_placeholder_visuals=True,
    )

    work1 = tmp_path / "attempt_1"
    vis0_a, *_ = pipe._generate_and_review_scene_visual(
        plan=plan,
        scene=plan.scenes[0],
        clip_dur=3.0,
        resolved_work=work1,
        ws_id=ws_id,
        production_run_id=run_id,
        prior_scene_paths=[],
        supports_ref_img=False,
        cancellation_token=None,
    )
    with pytest.raises(RuntimeError, match="simulated_crash_on_scene_1"):
        pipe._generate_and_review_scene_visual(
            plan=plan,
            scene=plan.scenes[1],
            clip_dur=3.0,
            resolved_work=work1,
            ws_id=ws_id,
            production_run_id=run_id,
            prior_scene_paths=[vis0_a.asset_path],
            supports_ref_img=False,
            cancellation_token=None,
        )
    assert vis_gen.calls == {0: 1, 1: 1}
    assert reviewer.calls == {0: 1, 1: 0}

    shutil.rmtree(work1)

    work2 = tmp_path / "attempt_2"
    vis0_b, _, qa0_b, *_ = pipe._generate_and_review_scene_visual(
        plan=plan,
        scene=plan.scenes[0],
        clip_dur=3.0,
        resolved_work=work2,
        ws_id=ws_id,
        production_run_id=run_id,
        prior_scene_paths=[],
        supports_ref_img=False,
        cancellation_token=None,
    )
    vis1_b, _, qa1_b, *_ = pipe._generate_and_review_scene_visual(
        plan=plan,
        scene=plan.scenes[1],
        clip_dur=3.0,
        resolved_work=work2,
        ws_id=ws_id,
        production_run_id=run_id,
        prior_scene_paths=[vis0_b.asset_path],
        supports_ref_img=False,
        cancellation_token=None,
    )
    assert vis_gen.calls == {0: 1, 1: 2}
    assert reviewer.calls == {0: 1, 1: 1}
    assert vis0_b.sha256_hash == vis0_a.sha256_hash
    assert qa0_b is not None and qa0_b.status == "PASS"
    assert qa1_b is not None and qa1_b.status == "PASS"
    assert vis1_b.asset_path.is_file()
