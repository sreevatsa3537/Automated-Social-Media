"""End-to-end FFmpeg integration test rendering a real 9:16 MP4 + verified AssetManifestV1."""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

import pytest

from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts.production_package import (
    AudioMixDirective,
    ProductionPackageV1,
    PublishMetadata,
    SceneDirective,
)
from media_platform.production import MediaProductionPipeline

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with FFmpeg installed to execute.",
    ),
]


def test_end_to_end_deterministic_short_render_passes_qa_and_emits_manifest(
    tmp_path: Path,
) -> None:
    assert shutil.which("ffmpeg") is not None, "ffmpeg must be installed in CI/integration env"
    assert shutil.which("ffprobe") is not None, "ffprobe must be installed in CI/integration env"

    store = LocalObjectStorageAdapter(root_dir=tmp_path / "object_store", bucket="test-media")
    store.ensure_bucket()

    pipeline = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=SyntheticVisualAdapter(),
        bgm=SyntheticBGMAdapter(),
        storage=store,
        platform_git_sha="phase4a-ci",
    )

    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    run_id = uuid.uuid4()
    pkg = ProductionPackageV1(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="ci-thriller:ep-001",
        hook_text="The disconnected cellar line left a voicemail at two AM.",
        scenes=(
            SceneDirective(
                scene_index=0,
                narration_text="The disconnected cellar line left a voicemail at two AM.",
                visual_prompt="Dim hallway with blinking voicemail LED",
                camera_motion="zoom_in",
                transition_in="cut",
                min_duration_sec=2.2,
            ),
            SceneDirective(
                scene_index=1,
                narration_text="Fresh brass filings glittered beneath the deadbolt lock.",
                visual_prompt="Flashlight beam across brass shavings on dark concrete",
                camera_motion="pan_right",
                transition_in="fade",
                min_duration_sec=2.2,
            ),
            SceneDirective(
                scene_index=2,
                narration_text="Then the iron latch slowly turned from inside the basement.",
                visual_prompt="Iron door handle turning in cold slate shadow",
                camera_motion="zoom_out",
                transition_in="dissolve",
                min_duration_sec=2.2,
            ),
        ),
        audio_mix=AudioMixDirective(
            voice_id="kokoro_af_heart",
            bgm_mood="dark_tension",
            target_lufs=-14.0,
            subtitle_margin_v=440,
        ),
        publish_metadata=PublishMetadata(
            title="The Cellar Line - Ep 1",
            description="Automated Phase 4A integration render verification.",
            tags=("thriller", "shorts"),
        ),
    )

    result = pipeline.produce_package(
        package=pkg,
        production_run_id=run_id,
        work_dir=tmp_path / "work",
        prefer_qsv=False,
    )

    # 1. Rendered MP4 exists, passes TechnicalQAGate, and is stored content-addressed
    assert result.final_video_path.is_file()
    assert result.qa_report.passed is True
    assert result.qa_report.width == 1080
    assert result.qa_report.height == 1920
    assert result.qa_report.fps == pytest.approx(30.0, abs=0.5)
    assert result.qa_report.video_codec == "h264"
    assert result.qa_report.audio_codec == "aac"
    assert result.qa_report.audio_sample_rate_hz == 48000
    assert result.qa_report.av_sync_delta_ms < 100.0
    assert result.qa_report.integrated_lufs is not None
    assert abs(result.qa_report.integrated_lufs - (-14.0)) <= 1.5
    assert result.qa_report.black_total_sec <= 1.0
    assert result.qa_report.silence_max_sec <= 2.5

    # 2. AssetManifestV1 and all provenance inputs exist in ObjectStoragePort and hash-verify
    assert store.exists(result.final_video_ref.object_key)
    assert store.exists(result.manifest_ref.object_key)
    assert store.exists(result.qa_report_ref.object_key)
    roles = [inp.role for inp in result.manifest.inputs]
    assert roles.count("voice_tts") == 3
    assert roles.count("word_alignment") == 3
    assert roles.count("scene_visual") == 3
    assert roles.count("subtitles_ass") == 1
    assert roles.count("bgm") == 1

    # 3. Verified download round-trip succeeds against recorded SHA-256
    downloaded = store.download_file_verified(
        result.final_video_ref.object_key,
        tmp_path / "downloaded_final.mp4",
        expected_sha256=result.manifest.final_video_sha256,
    )
    assert downloaded.stat().st_size == result.final_video_ref.byte_size
