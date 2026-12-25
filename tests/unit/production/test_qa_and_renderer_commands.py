"""Unit tests for FFmpeg filtergraph builder, QSV->libx264 fallback, loudnorm & QA parsers."""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.production import (
    FFmpegRenderer,
    PlannedScene,
    SceneBuildPlan,
    TechnicalQAGate,
    build_render_filtergraph,
    parse_blackdetect_total_sec,
    parse_ebur128_integrated_lufs,
    parse_ffprobe_streams,
    parse_loudnorm_json,
    parse_silencedetect_max_sec,
)


def test_build_render_filtergraph_covers_all_camera_motions_and_blocks_unsafe_ass() -> None:
    scenes = (
        PlannedScene(
            scene_index=0,
            narration_text="Beat zero.",
            visual_prompt="Prompt zero",
            camera_motion="static",
            transition_in="cut",
            min_duration_sec=2.0,
            transition_duration_sec=0.0,
        ),
        PlannedScene(
            scene_index=1,
            narration_text="Beat one.",
            visual_prompt="Prompt one",
            camera_motion="zoom_in",
            transition_in="fade",
            min_duration_sec=2.0,
            transition_duration_sec=0.35,
        ),
        PlannedScene(
            scene_index=2,
            narration_text="Beat two.",
            visual_prompt="Prompt two",
            camera_motion="zoom_out",
            transition_in="dissolve",
            min_duration_sec=2.0,
            transition_duration_sec=0.35,
        ),
        PlannedScene(
            scene_index=3,
            narration_text="Beat three.",
            visual_prompt="Prompt three",
            camera_motion="pan_left",
            transition_in="cut",
            min_duration_sec=2.0,
            transition_duration_sec=0.0,
        ),
        PlannedScene(
            scene_index=4,
            narration_text="Beat four.",
            visual_prompt="Prompt four",
            camera_motion="pan_right",
            transition_in="fade",
            min_duration_sec=2.0,
            transition_duration_sec=0.35,
        ),
    )
    fg = build_render_filtergraph(
        scenes=scenes,
        clip_durations=[2.35, 2.35, 2.0, 2.35, 2.0],
        transition_durations=[0.0, 0.35, 0.35, 0.0, 0.35],
        xfade_offsets=[2.0, 4.0, 6.0, 8.0],
        width=1080,
        height=1920,
        fps=30,
        ass_filename="subtitles.ass",
    )
    assert "zoompan=" in fg
    assert "xfade=transition=fade:duration=0.350:offset=2.0000" in fg
    assert "xfade=transition=dissolve:duration=0.350:offset=4.0000" in fg
    assert "concat=n=2:v=1:a=0" in fg
    assert "ass=subtitles.ass" in fg
    assert "drawtext" not in fg

    with pytest.raises(SecurityViolationError, match="Unsafe ASS filename"):
        build_render_filtergraph(
            scenes=scenes[:1],
            clip_durations=[2.0],
            transition_durations=[0.0],
            xfade_offsets=[],
            width=1080,
            height=1920,
            fps=30,
            ass_filename="bad;rm.ass",
        )


def test_ffmpeg_renderer_falls_back_from_h264_qsv_to_libx264(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    img0 = tmp_path / "s0.png"
    img0.write_bytes(b"png-bytes")
    audio = tmp_path / "mix.wav"
    audio.write_bytes(b"wav-bytes")
    ass_file = tmp_path / "subtitles.ass"
    ass_file.write_text("[Script Info]\n", encoding="utf-8")

    plan = SceneBuildPlan(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        source_reference_id="ep-1",
        production_package_sha256="a" * 64,
        voice_id="v1",
        bgm_mood="dark",
        target_lufs=-14.0,
        subtitle_margin_v=440,
        scenes=(
            PlannedScene(
                scene_index=0,
                narration_text="Only scene.",
                visual_prompt="Noir corridor",
                camera_motion="zoom_in",
                transition_in="cut",
                min_duration_sec=2.0,
                transition_duration_sec=0.0,
            ),
        ),
    )

    seen_encoders: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("shell") is False
        if cmd[1] == "-version":
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 7.1-test\n", stderr="")
        enc = cmd[cmd.index("-c:v") + 1]
        seen_encoders.append(enc)
        if enc == "h264_qsv":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="QSV device unavailable")
        Path(cmd[-1]).write_bytes(b"fake-mp4-output-bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    res = FFmpegRenderer().render(
        plan=plan,
        scene_image_paths=[img0],
        clip_durations=[2.5],
        transition_durations=[0.0],
        xfade_offsets=[],
        mixed_audio_path=audio,
        ass_subtitle_path=ass_file,
        work_dir=tmp_path,
        output_mp4_path=tmp_path / "out.mp4",
        prefer_qsv=True,
    )
    assert seen_encoders == ["h264_qsv", "libx264"]
    assert res.video_encoder == "libx264"
    assert res.video_path.is_file()


def test_loudnorm_and_technical_qa_parsers_enforce_thresholds() -> None:
    stderr_loudnorm = """
[Parsed_loudnorm_4 @ 0x1]
{
    "input_i" : "-18.42",
    "input_tp" : "-3.10",
    "input_lra" : "6.40",
    "input_thresh" : "-28.90",
    "target_offset" : "0.35"
}
"""
    stats = parse_loudnorm_json(stderr_loudnorm)
    assert stats.input_i == pytest.approx(-18.42)
    assert stats.target_offset == pytest.approx(0.35)

    with pytest.raises(ValidationGateError, match="non-finite"):
        parse_loudnorm_json(
            '{"input_i":"-inf","input_tp":"-inf","input_lra":"0","input_thresh":"-inf","target_offset":"0"}'
        )

    probe_json = json.dumps(
        {
            "format": {"duration": "8.500"},
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1920,
                    "avg_frame_rate": "30/1",
                    "duration": "8.500",
                },
                {
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "sample_rate": "48000",
                    "duration": "8.530",
                },
            ],
        }
    )
    parsed = parse_ffprobe_streams(probe_json)
    assert parsed["width"] == 1080
    assert parsed["fps"] == 30.0

    filter_stderr = (
        "[blackdetect @ 0x1] black_start:0 black_end:0.30 black_duration:0.30\n"
        "[silencedetect @ 0x2] silence_end: 4.5 | silence_duration: 0.80\n"
        "Summary:\n"
        "  Integrated loudness:\n"
        "    I:         -14.2 LUFS\n"
    )
    assert parse_ebur128_integrated_lufs(filter_stderr) == pytest.approx(-14.2)
    assert parse_blackdetect_total_sec(filter_stderr) == pytest.approx(0.30)
    assert parse_silencedetect_max_sec(filter_stderr) == pytest.approx(0.80)

    qa = TechnicalQAGate()
    good_report = qa.evaluate_parsed(
        probe=parsed,
        integrated_lufs=-14.2,
        black_total_sec=0.30,
        silence_max_sec=0.80,
    )
    assert good_report.passed is True
    assert good_report.av_sync_delta_ms == pytest.approx(30.0)
    assert len(good_report.canonical_sha256()) == 64

    # Drift > 100ms, bad loudness, black frames, and silence all trigger failures
    bad_probe = dict(parsed, audio_duration_sec=8.85)
    bad_report = qa.evaluate_parsed(
        probe=bad_probe,
        integrated_lufs=-22.5,
        black_total_sec=1.8,
        silence_max_sec=3.2,
    )
    assert bad_report.passed is False
    assert any("A/V sync delta" in f for f in bad_report.failures)
    assert any("Integrated loudness" in f for f in bad_report.failures)
    assert any("Black frames" in f for f in bad_report.failures)
    assert any("Dead audio silence" in f for f in bad_report.failures)
