"""PostgreSQL 16 + ObjectStorage + FFmpeg full-pipeline checkpoint recovery tests (Stage 5)."""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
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
from media_platform.control.checkpoints import PostgresProductionCheckpointStore
from media_platform.db.models.core import Channel, ProductionRun, Workspace
from media_platform.db.session import session_scope
from media_platform.ports.media import SceneVisualResult
from media_platform.production import (
    FFmpegAudioMixer,
    FFmpegRenderer,
    MediaProductionPipeline,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with PostgreSQL 16 and FFmpeg running to execute.",
    ),
]


def _make_shot(scene_index: int) -> ShotPlan:
    return ShotPlan(
        shot_id=f"ckpt:ep001:s{scene_index:02d}:v1",
        episode_number=1,
        scene_index=scene_index,
        plan_version=1,
        script_beat_id=f"ep001_beat_{scene_index:02d}",
        narration_excerpt=f"Scene {scene_index} narration for checkpoint test.",
        dramatic_purpose=f"Test checkpoint recovery on scene {scene_index}.",
        required_visual_evidence=f"Mara beside rotary phone in scene {scene_index}",
        environment_layout="Concrete basement with wooden stairs.",
        character_blocking=(
            CharacterBlocking(
                character_id="Mara",
                position_in_scene="left foreground",
                body_orientation="facing stairs",
                gaze_direction="looking at phone",
                pose="kneeling",
                physical_action="reaching toward phone",
                interacting_with_props=("rotary_telephone",),
                wardrobe_anchor="damp charcoal raincoat",
            ),
        ),
        prop_placements=(
            PropPlacement(
                prop_id="rotary_telephone",
                spatial_location="concrete floor",
                state="intact on floor",
                interaction_mode="reaching",
            ),
        ),
        camera=CameraComposition(
            shot_size="medium",
            camera_angle="eye_level",
            camera_position="two meters right of stairs",
            subject_framing="Mara center-left",
            midground="Mara reaching toward rotary phone",
            focus_hierarchy="sharp on phone",
        ),
        constraints=ShotVisualConstraints(
            required_visible_details=("wooden stairs", "rotary phone"),
            lighting_requirements="cold flashlight beam",
        ),
        continuity=ShotContinuityRef(
            location_id="cellar_room",
            environment_type="interior",
            time_of_day="night",
            previous_reference_scene=0 if scene_index > 0 else None,
        ),
    )


def _make_v2_package(
    ws_id: uuid.UUID,
    ch_id: uuid.UUID,
    *,
    scene1_narration: str = "Scene one narration for checkpoint test.",
) -> ProductionPackageV2:
    return ProductionPackageV2(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="ckpt:ep-001",
        hook_text="The cellar phone rang twice.",
        scenes=(
            SceneDirectiveV2(
                scene_index=0,
                narration_text="Scene zero narration for checkpoint test.",
                visual_prompt="Dark concrete basement room with rotary phone.",
                min_duration_sec=2.0,
            ),
            SceneDirectiveV2(
                scene_index=1,
                narration_text=scene1_narration,
                visual_prompt="Wooden staircase casting shadows on floor.",
                min_duration_sec=2.0,
            ),
        ),
        audio_mix=AudioMixDirective(voice_id="kokoro_af_heart"),
        narrator=NarratorVoiceConfig(
            tts_provider="synthetic",
            voice_profile_id="kokoro_af_heart",
        ),
        visual_continuity=VisualContinuitySpec(
            primary_location_id="cellar_room",
            primary_location_description="Concrete basement",
            environment_type="interior",
            time_of_day="night",
            lighting_palette="deep charcoal",
            color_grade="noir",
            cinematic_style_anchor="thriller",
        ),
        shot_plan_batch=ShotPlanBatch(episode_number=1, shots=(_make_shot(0), _make_shot(1))),
        publish_metadata=PublishMetadata(title="Checkpoint Resume E2E"),
    )


class _InstrumentedHarness:
    """Deterministic full-pipeline test harness with per-stage call counters & failure injection."""

    def __init__(self, *, fail_at: str | None = None) -> None:
        self.fail_at = fail_at
        self.counts: dict[str, int] = {
            "tts": 0,
            "align": 0,
            "visual_0": 0,
            "visual_1": 0,
            "vqa_0": 0,
            "vqa_1": 0,
            "bgm": 0,
            "mix": 0,
            "render": 0,
        }
        outer = self

        class _TTS(SyntheticTTSAdapter):
            def synthesize(self, *, text: str, voice_id: str, output_path: Path) -> Any:
                outer.counts["tts"] += 1
                return super().synthesize(text=text, voice_id=voice_id, output_path=output_path)

        class _Align(ProportionalAlignmentAdapter):
            def align(self, **kwargs: Any) -> Any:
                if outer.fail_at == "after_tts":
                    outer.fail_at = None
                    raise RuntimeError("injected_failure_after_tts")
                outer.counts["align"] += 1
                return super().align(**kwargs)

        class _Vis(SyntheticVisualAdapter):
            def generate_scene_visual(self, **kwargs: Any) -> Any:
                idx = int(kwargs["scene_index"])
                if outer.fail_at == "after_align" and idx == 0:
                    outer.fail_at = None
                    raise RuntimeError("injected_failure_after_align")
                if outer.fail_at == "after_scene0_qa" and idx == 1:
                    outer.fail_at = None
                    raise RuntimeError("injected_failure_after_scene0_qa")
                outer.counts[f"visual_{idx}"] += 1
                return super().generate_scene_visual(**kwargs)

        class _VQA:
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
                _ = (
                    narration_text,
                    workspace_id,
                    production_run_id,
                    continuity_summary,
                    cancellation_check,
                )
                outer.counts[f"vqa_{visual.scene_index}"] += 1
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
                            explanation="Pass",
                        ),
                    ),
                    summary="PASS",
                    human_review_required=True,
                )

        class _BGM(SyntheticBGMAdapter):
            def generate_bgm(self, *, mood: str, duration_sec: float, output_path: Path) -> Any:
                outer.counts["bgm"] += 1
                return super().generate_bgm(
                    mood=mood, duration_sec=duration_sec, output_path=output_path
                )

        class _Mixer(FFmpegAudioMixer):
            def mix_two_pass_lufs(self, **kwargs: Any) -> Any:
                if outer.fail_at == "after_bgm":
                    outer.fail_at = None
                    raise RuntimeError("injected_failure_after_bgm")
                outer.counts["mix"] += 1
                return super().mix_two_pass_lufs(**kwargs)

        class _Renderer(FFmpegRenderer):
            def render(self, **kwargs: Any) -> Any:
                if outer.fail_at == "after_mix":
                    outer.fail_at = None
                    raise RuntimeError("injected_failure_after_mix")
                outer.counts["render"] += 1
                return super().render(**kwargs)

        self.tts = _TTS()
        self.aligner = _Align()
        self.visuals = _Vis()
        self.reviewer = _VQA()
        self.bgm = _BGM()
        self.mixer = _Mixer()
        self.renderer = _Renderer()

    def build_pipeline(
        self,
        *,
        storage: LocalObjectStorageAdapter,
        checkpoint_store: PostgresProductionCheckpointStore,
    ) -> MediaProductionPipeline:
        return MediaProductionPipeline(
            tts=self.tts,
            aligner=self.aligner,
            visuals=self.visuals,
            bgm=self.bgm,
            storage=storage,
            audio_mixer=self.mixer,
            renderer=self.renderer,
            shot_plan_qa_reviewer=self.reviewer,
            checkpoint_store=checkpoint_store,
            allow_placeholder_visuals=True,
        )


def _seed_run(
    pg_session_factory: sessionmaker[Session],
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    ws_id, ch_id, run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"ckpt-ws-{ws_id.hex[:8]}", name="Ckpt WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="ch1", name="Ch1"))
        session.flush()
        session.add(
            ProductionRun(id=run_id, workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION")
        )
    return ws_id, ch_id, run_id


@pytest.mark.parametrize(
    "fail_point",
    ["after_tts", "after_align", "after_scene0_qa", "after_bgm", "after_mix"],
)
def test_full_pipeline_interruption_scratch_deletion_and_resumption_at_every_stage(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
    fail_point: str,
) -> None:
    ws_id, ch_id, run_id = _seed_run(pg_session_factory)
    store = LocalObjectStorageAdapter(root_dir=tmp_path / f"store_{fail_point}")
    store.ensure_bucket()
    ckpt_store = PostgresProductionCheckpointStore(
        session_factory=pg_session_factory,
        storage=store,
    )
    pkg = _make_v2_package(ws_id, ch_id)
    harness = _InstrumentedHarness(fail_at=fail_point)
    pipe = harness.build_pipeline(storage=store, checkpoint_store=ckpt_store)

    work1 = tmp_path / f"attempt1_{fail_point}"
    with pytest.raises(RuntimeError, match=f"injected_failure_{fail_point}"):
        pipe.produce_package(
            package=pkg,
            production_run_id=run_id,
            work_dir=work1,
            prefer_qsv=False,
        )

    # Completely delete scratch directory before retry
    shutil.rmtree(work1)

    work2 = tmp_path / f"attempt2_{fail_point}"
    res2 = pipe.produce_package(
        package=pkg,
        production_run_id=run_id,
        work_dir=work2,
        prefer_qsv=False,
    )
    assert res2.qa_report.passed is True
    assert res2.final_video_path.is_file()
    assert res2.manifest.final_video_sha256 == res2.final_video_ref.sha256_hash

    # Every completed stage executed AT MOST ONCE across both attempts!
    assert harness.counts["tts"] == 2
    assert harness.counts["align"] == 2
    assert harness.counts["visual_0"] == 1
    assert harness.counts["visual_1"] == 1
    assert harness.counts["vqa_0"] == 1
    assert harness.counts["vqa_1"] == 1
    assert harness.counts["bgm"] == 1
    assert harness.counts["mix"] == 1
    assert harness.counts["render"] == 1


def test_full_pipeline_final_render_reuse_and_upstream_mutation_selective_invalidation(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    ws_id, ch_id, run_id = _seed_run(pg_session_factory)
    store = LocalObjectStorageAdapter(root_dir=tmp_path / "obj_store")
    store.ensure_bucket()
    ckpt_store = PostgresProductionCheckpointStore(
        session_factory=pg_session_factory,
        storage=store,
    )
    pkg_v1 = _make_v2_package(ws_id, ch_id)
    harness = _InstrumentedHarness(fail_at=None)
    pipe = harness.build_pipeline(storage=store, checkpoint_store=ckpt_store)

    # 1. Full initial run
    work1 = tmp_path / "run_1"
    res1 = pipe.produce_package(
        package=pkg_v1,
        production_run_id=run_id,
        work_dir=work1,
        prefer_qsv=False,
    )
    assert harness.counts == {
        "tts": 2,
        "align": 2,
        "visual_0": 1,
        "visual_1": 1,
        "vqa_0": 1,
        "vqa_1": 1,
        "bgm": 1,
        "mix": 1,
        "render": 1,
    }

    # 2. Delete scratch dir & retry identical package -> ZERO repeated calls (including render!)
    shutil.rmtree(work1)
    work2 = tmp_path / "run_2"
    res2 = pipe.produce_package(
        package=pkg_v1,
        production_run_id=run_id,
        work_dir=work2,
        prefer_qsv=False,
    )
    assert harness.counts == {
        "tts": 2,
        "align": 2,
        "visual_0": 1,
        "visual_1": 1,
        "vqa_0": 1,
        "vqa_1": 1,
        "bgm": 1,
        "mix": 1,
        "render": 1,
    }
    assert res2.final_video_ref.sha256_hash == res1.final_video_ref.sha256_hash
    assert res2.manifest.final_video_sha256 == res1.manifest.final_video_sha256

    # 3. Mutate Scene 1 narration -> Scene 0 reused, Scene 1 + mix + render recompute!
    shutil.rmtree(work2)
    pkg_mutated = _make_v2_package(
        ws_id,
        ch_id,
        scene1_narration="Mutated scene one narration invalidating downstream audio and render.",
    )
    work3 = tmp_path / "run_3_mutated"
    res3 = pipe.produce_package(
        package=pkg_mutated,
        production_run_id=run_id,
        work_dir=work3,
        prefer_qsv=False,
    )
    assert res3.qa_report.passed is True
    assert harness.counts["tts"] == 3  # Only scene 1 TTS re-ran; scene 0 reused!
    assert harness.counts["align"] == 3  # Only scene 1 align re-ran; scene 0 reused!
    assert harness.counts["visual_0"] == 1  # Scene 0 visual+QA reused!
    assert harness.counts["vqa_0"] == 1
    assert harness.counts["mix"] == 2  # Downstream mix invalidated & recomputed
    assert harness.counts["render"] == 2  # Downstream final render invalidated & recomputed
    assert res3.final_video_ref.sha256_hash != res1.final_video_ref.sha256_hash
