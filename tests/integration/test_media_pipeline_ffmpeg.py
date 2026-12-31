"""End-to-end FFmpeg integration tests for real video footage validation, contact sheets & QA."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from media_platform.adapters.media import (
    LocalFootageDirectoryAdapter,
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
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.ports.media import SceneVisualResult, build_scene_visual_prompt
from media_platform.production import MediaProductionPipeline, VisualAssetValidator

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


def _make_animated_video_clip(path: Path, *, lavfi_source: str, duration_sec: float = 3.5) -> None:
    """Create a real moving, richly textured H.264 MP4 clip via FFmpeg lavfi for CI verification."""
    path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            lavfi_source,
            "-t",
            f"{duration_sec:.2f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        shell=False,
        check=False,
    )
    assert res.returncode == 0, f"FFmpeg fixture clip generation failed: {res.stderr[-500:]}"


def _build_three_scene_package() -> ProductionPackageV1:
    return ProductionPackageV1(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        engine_type="FICTION",
        source_reference_id="ci-thriller:ep-001",
        hook_text="The disconnected cellar line left a voicemail at two fourteen AM.",
        scenes=(
            SceneDirective(
                scene_index=0,
                narration_text="The disconnected cellar line left a voicemail at two fourteen AM.",
                visual_prompt="Dark bedroom nightstand digital clock glowing 2:14 AM in shadows",
                camera_motion="zoom_in",
                transition_in="cut",
                min_duration_sec=2.2,
            ),
            SceneDirective(
                scene_index=1,
                narration_text="Fresh brass filings glittered beneath the deadbolt lock.",
                visual_prompt="Macro flashlight beam across brass filings beside steel deadbolt",
                camera_motion="pan_right",
                transition_in="fade",
                min_duration_sec=2.2,
            ),
            SceneDirective(
                scene_index=2,
                narration_text="Then the iron cellar latch clicked open from inside the basement.",
                visual_prompt="Close-up iron cellar door latch clicking open in dark basement",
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
            description="Automated Phase 4 integration render verification.",
            tags=("thriller", "shorts"),
        ),
    )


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
        allow_placeholder_visuals=True,
        platform_git_sha="phase4b1-ci",
    )

    pkg = _build_three_scene_package()
    run_id = uuid.uuid4()
    work1 = tmp_path / "work_attempt_1"
    result = pipeline.produce_package(
        package=pkg,
        production_run_id=run_id,
        work_dir=work1,
        prefer_qsv=False,
    )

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

    assert result.manifest.manifest_schema_version == "2.0"
    assert store.exists(result.final_video_ref.object_key)
    assert store.exists(result.manifest_ref.object_key)
    assert store.exists(result.qa_report_ref.object_key)
    assert store.exists(result.voice_master_ref.object_key)
    assert store.exists(result.mixed_audio_ref.object_key)
    assert result.contact_sheet_path is not None and result.contact_sheet_path.is_file()
    assert result.contact_sheet_ref is not None and store.exists(result.contact_sheet_ref.object_key)
    assert result.visual_semantic_audit is not None
    assert result.visual_semantic_audit.status == "UNVERIFIED"

    roles = [inp.role for inp in result.manifest.inputs]
    assert roles.count("voice_tts") == 3
    assert roles.count("word_alignment") == 3
    assert roles.count("scene_visual") == 3
    assert roles.count("subtitles_ass") == 1
    assert roles.count("bgm") == 1
    assert roles.count("voice_master") == 1
    assert roles.count("mixed_audio") == 1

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

    downloaded_mp4 = store.download_file_verified(
        result.final_video_ref.object_key,
        tmp_path / "downloaded_final.mp4",
        expected_sha256=result.manifest.final_video_sha256,
    )
    assert downloaded_mp4.stat().st_size == result.final_video_ref.byte_size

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


def test_real_video_footage_pipeline_strict_validation_contact_sheet_and_placeholder_rejection(
    tmp_path: Path,
) -> None:
    """Verify production pipeline rejects placeholders/bad clips and composes real video clips."""
    assert shutil.which("ffmpeg") is not None
    assert shutil.which("ffprobe") is not None

    store = LocalObjectStorageAdapter(root_dir=tmp_path / "strict_store", bucket="strict-media")
    store.ensure_bucket()
    pkg = _build_three_scene_package()

    # 1. Default production pipeline MUST reject SyntheticVisualAdapter immediately
    strict_synth_pipeline = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=SyntheticVisualAdapter(),
        bgm=SyntheticBGMAdapter(),
        storage=store,
        platform_git_sha="p0-strict",
    )
    with pytest.raises(SecurityViolationError, match="placeholder/synthetic visual"):
        strict_synth_pipeline.produce_package(
            package=pkg,
            production_run_id=uuid.uuid4(),
            work_dir=tmp_path / "work_rejected_synth",
            prefer_qsv=False,
        )

    # 2. Build 3 distinct, bright, continuously moving textured video clips (zero black frames)
    footage_dir = tmp_path / "real_clips"
    clip_clock = footage_dir / "night_clock.mp4"
    clip_brass = footage_dir / "brass_filings.mp4"
    clip_latch = footage_dir / "cellar_latch.mp4"
    _make_animated_video_clip(clip_clock, lavfi_source="testsrc2=size=540x960:rate=30")
    _make_animated_video_clip(
        clip_brass,
        lavfi_source="testsrc=size=540x960:rate=30,hue=h=120+t*110",
    )
    _make_animated_video_clip(
        clip_latch,
        lavfi_source="testsrc2=size=540x960:rate=30,vflip,hflip,negate,hue=h=60+t*130",
    )

    (footage_dir / "scenes.json").write_text(
        json.dumps(
            {
                "0": {"file": "night_clock.mp4", "tags": ["clock", "night", "dark", "bedroom"]},
                "1": {"file": "brass_filings.mp4", "tags": ["brass", "filings", "deadbolt"]},
                "2": {"file": "cellar_latch.mp4", "tags": ["cellar", "latch", "basement", "door"]},
            }
        ),
        encoding="utf-8",
    )

    real_pipeline = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=LocalFootageDirectoryAdapter(footage_dir=footage_dir),
        bgm=SyntheticBGMAdapter(),
        storage=store,
        allow_placeholder_visuals=False,
        require_video_visuals=True,
        platform_git_sha="p0-video-ci",
    )
    res = real_pipeline.produce_package(
        package=pkg,
        production_run_id=uuid.uuid4(),
        work_dir=tmp_path / "work_real_video",
        prefer_qsv=False,
    )
    assert res.final_video_path.is_file()
    assert res.qa_report.passed is True
    assert res.visual_validation is not None and res.visual_validation.passed is True
    assert len(res.scene_visual_results) == 3
    assert all(v.media_type == "video" for v in res.scene_visual_results)
    assert all(
        r.motion_score is not None and r.motion_score >= 0.5
        for r in res.visual_validation.scene_reports
    )
    assert res.contact_sheet_path is not None and res.contact_sheet_path.is_file()
    assert res.contact_sheet_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert res.contact_sheet_manifest_path is not None
    assert res.contact_sheet_manifest_path.is_file()

    # 3. Negative validator tests: solid-color video, spoofed geometric PNG, duplicate scenes
    validator = VisualAssetValidator(allow_placeholder_visuals=False, require_video_footage=True)
    spec0 = build_scene_visual_prompt(
        scene_index=0,
        visual_prompt=pkg.scenes[0].visual_prompt,
        narration_text=pkg.scenes[0].narration_text,
    )

    solid_mp4 = tmp_path / "bad_solid.mp4"
    _make_animated_video_clip(solid_mp4, lavfi_source="color=c=0x1e2430:size=540x960:rate=30")
    solid_vis = SceneVisualResult(
        scene_index=0,
        image_path=solid_mp4,
        media_type="video",
        width=540,
        height=960,
        duration_sec=3.5,
        fps=30.0,
        sha256_hash=_sha256_file(solid_mp4),
        source_provider="custom_video",
        model_id="test",
        params_hash="a" * 64,
        prompt_used=spec0.cinematic_prompt,
        is_placeholder=False,
    )
    with pytest.raises(ValidationGateError, match="Solid-color/blank"):
        validator.validate_scene_assets(visual_results=[solid_vis], prompt_specs=[spec0])

    # Spoofed geometric band PNG pretending not to be a placeholder MUST STILL be caught
    # (either as a flat geometric color-band/rectangle or solid-color/blank placeholder frame)
    spoof_png = tmp_path / "spoof_band.png"
    synth_res = SyntheticVisualAdapter().generate_scene_visual(
        scene_index=0,
        visual_prompt="night clock",
        width=540,
        height=960,
        output_path=spoof_png,
    )
    spoof_vis = synth_res.model_copy(
        update={
            "source_provider": "spoofed_provider",
            "is_placeholder": False,
            "prompt_used": spec0.cinematic_prompt,
        }
    )
    img_validator = VisualAssetValidator(
        allow_placeholder_visuals=False,
        require_video_footage=False,
    )
    with pytest.raises(
        ValidationGateError,
        match=r"(?:Flat geometric color-band/rectangle|Solid-color/blank) placeholder",
    ):
        img_validator.validate_scene_assets(visual_results=[spoof_vis], prompt_specs=[spec0])

    # Duplicate video across two scenes MUST be rejected
    dup0 = res.scene_visual_results[0]
    dup1 = dup0.model_copy(update={"scene_index": 1})
    spec1 = build_scene_visual_prompt(
        scene_index=1,
        visual_prompt=pkg.scenes[1].visual_prompt,
        narration_text=pkg.scenes[1].narration_text,
    )
    with pytest.raises(ValidationGateError, match="duplicates exact visual file"):
        validator.validate_scene_assets(visual_results=[dup0, dup1], prompt_specs=[spec0, spec1])
