"""End-to-end FFmpeg integration test rendering a real 9:16 MP4 + verified AssetManifestV2."""

from __future__ import annotations

import hashlib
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


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def test_end_to_end_deterministic_short_render_passes_qa_audio_provenance_and_retry_idempotency(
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
        platform_git_sha="phase4b1-ci",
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
            description="Automated Phase 4B.1 integration render verification.",
            tags=("thriller", "shorts"),
        ),
    )

    work1 = tmp_path / "work_attempt_1"
    result = pipeline.produce_package(
        package=pkg,
        production_run_id=run_id,
        work_dir=work1,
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

    # 2. AssetManifestV2 captures full derived audio provenance (voice_master & mixed_audio)
    assert result.manifest.manifest_schema_version == "2.0"
    assert store.exists(result.final_video_ref.object_key)
    assert store.exists(result.manifest_ref.object_key)
    assert store.exists(result.qa_report_ref.object_key)
    assert store.exists(result.voice_master_ref.object_key)
    assert store.exists(result.mixed_audio_ref.object_key)
    roles = [inp.role for inp in result.manifest.inputs]
    assert roles.count("voice_tts") == 3
    assert roles.count("word_alignment") == 3
    assert roles.count("scene_visual") == 3
    assert roles.count("subtitles_ass") == 1
    assert roles.count("bgm") == 1
    assert roles.count("voice_master") == 1
    assert roles.count("mixed_audio") == 1

    # 3. Download stored mixed audio and verify SHA-256 against manifest AND exact file rendered
    renderer_mixed_wav = work1 / "audio" / "mixed_master.wav"
    assert renderer_mixed_wav.is_file()
    local_mixed_sha = _sha256_file(renderer_mixed_wav)
    assert local_mixed_sha == result.manifest.audio_mix.mixed_audio_sha256
    assert local_mixed_sha == result.mixed_audio_ref.sha256_hash

    downloaded_mixed = store.download_file_verified(
        result.manifest.audio_mix.mixed_audio_object_key,
        tmp_path / "downloaded_mixed.wav",
        expected_sha256=result.manifest.audio_mix.mixed_audio_sha256,
    )
    assert _sha256_file(downloaded_mixed) == local_mixed_sha

    # 4. Verified MP4 download round-trip succeeds against recorded SHA-256
    downloaded_mp4 = store.download_file_verified(
        result.final_video_ref.object_key,
        tmp_path / "downloaded_final.mp4",
        expected_sha256=result.manifest.final_video_sha256,
    )
    assert downloaded_mp4.stat().st_size == result.final_video_ref.byte_size

    # 5. Deterministic retry idempotency: identical retry yields identical artifact IDs
    work2 = tmp_path / "work_attempt_2"
    retry_result = pipeline.produce_package(
        package=pkg,
        production_run_id=run_id,
        work_dir=work2,
        prefer_qsv=False,
    )
    assert retry_result.manifest.audio_mix.mixed_audio_artifact_id == (
        result.manifest.audio_mix.mixed_audio_artifact_id
    )
    assert retry_result.manifest.audio_mix.voice_master_artifact_id == (
        result.manifest.audio_mix.voice_master_artifact_id
    )
    assert retry_result.manifest.final_video_artifact_id == (
        result.manifest.final_video_artifact_id
    )
    assert [i.artifact_id for i in retry_result.manifest.inputs] == [
        i.artifact_id for i in result.manifest.inputs
    ]
    if (
        retry_result.final_video_ref.sha256_hash == result.final_video_ref.sha256_hash
        and retry_result.mixed_audio_ref.sha256_hash == result.mixed_audio_ref.sha256_hash
    ):
        assert retry_result.manifest_sha256 == result.manifest_sha256
