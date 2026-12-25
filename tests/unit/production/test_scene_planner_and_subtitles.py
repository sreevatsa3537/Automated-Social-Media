"""Unit tests for ScenePlanner, xfade offset math, ASS subtitle compiler, and voice padding."""

from __future__ import annotations

import uuid
import wave
from pathlib import Path

import pytest

from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)
from media_platform.contracts.production_package import (
    AudioMixDirective,
    ProductionPackageV1,
    PublishMetadata,
    SceneDirective,
)
from media_platform.core.errors import ValidationGateError
from media_platform.ports.media import WordTiming
from media_platform.production import (
    MIN_SUBTITLE_MARGIN_V,
    ScenePlanner,
    build_padded_voice_track,
    compile_ass_subtitles,
    compute_xfade_offsets,
    format_ass_timestamp,
    resolve_scene_timings,
    sanitize_ass_text,
)


def _sample_package() -> ProductionPackageV1:
    return ProductionPackageV1(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        engine_type="FICTION",
        source_reference_id="series:ep-001",
        hook_text="The dead phone rang at two AM.",
        scenes=(
            SceneDirective(
                scene_index=0,
                narration_text="The dead phone rang at two AM.",
                visual_prompt="Dark hallway with dead landline",
                camera_motion="zoom_in",
                transition_in="cut",
                min_duration_sec=2.5,
            ),
            SceneDirective(
                scene_index=1,
                narration_text="Fresh brass dust sat beneath the lock.",
                visual_prompt="Flashlight beam on brass dust",
                camera_motion="pan_left",
                transition_in="fade",
                min_duration_sec=3.0,
            ),
            SceneDirective(
                scene_index=2,
                narration_text="Someone turned the basement latch from outside.",
                visual_prompt="Iron basement handle rotating slowly",
                camera_motion="zoom_out",
                transition_in="dissolve",
                min_duration_sec=2.5,
            ),
        ),
        audio_mix=AudioMixDirective(voice_id="kokoro_af_heart", subtitle_margin_v=460),
        publish_metadata=PublishMetadata(title="The Basement Line - Ep 1"),
    )


def test_compute_xfade_offsets_and_zero_drift_scene_timings() -> None:
    # Single scene -> 0 transitions
    assert compute_xfade_offsets([4.0], [0.0]) == []

    # 3 scenes with fade (0.35s) and dissolve (0.35s)
    offsets = compute_xfade_offsets([3.35, 3.85, 2.5], [0.0, 0.35, 0.35])
    assert offsets == [3.0, 6.5]

    # Exact zero-drift invariant: sum(slots) == sum(clips) - sum(transitions[1:])
    plan = ScenePlanner().plan(_sample_package())
    slots, clips, transitions, xfade_offs = resolve_scene_timings(plan, [2.1, 3.4, 2.0])
    total_audio_slot = round(sum(slots), 3)
    total_video_dur = round(sum(clips) - sum(transitions[1:]), 3)
    assert total_audio_slot == total_video_dur
    assert xfade_offs == [slots[0], round(slots[0] + slots[1], 4)]

    # Transition exceeding clip duration fails closed
    with pytest.raises(ValidationGateError, match="strictly less than"):
        compute_xfade_offsets([1.0, 1.0], [0.0, 1.2])


def test_scene_planner_rejects_non_contiguous_indices() -> None:
    pkg = _sample_package()
    bad_pkg = pkg.model_copy(
        update={
            "scenes": (
                pkg.scenes[0],
                pkg.scenes[1].model_copy(update={"scene_index": 5}),
            )
        }
    )
    with pytest.raises(ValidationGateError, match="contiguous"):
        ScenePlanner().plan(bad_pkg)


def test_ass_subtitle_compiler_sanitizes_injections_and_enforces_margin_floor(
    tmp_path: Path,
) -> None:
    assert sanitize_ass_text(r"{\pos(0,0)\fnEvil}Hello\Nworld\x07!") == "Hello world\\x07!"[:12] or (
        "{" not in sanitize_ass_text(r"{\pos(0,0)}Hello\Nworld")
    )
    cleaned = sanitize_ass_text("{\\pos(0,0)\\fnEvil}Hello\\Nworld\x00\t{stray}")
    assert cleaned == "Hello world"
    assert format_ass_timestamp(65.234) == "0:01:05.23"

    words = (
        WordTiming(word="{\\an8}The", start_sec=0.0, end_sec=0.35),
        WordTiming(word="cellar\\Ndoor", start_sec=0.36, end_sec=0.80),
        WordTiming(word="opened.", start_sec=0.81, end_sec=1.30),
    )

    with pytest.raises(ValidationGateError, match="safe-zone floor"):
        compile_ass_subtitles(
            words=words,
            output_path=tmp_path / "bad.ass",
            margin_v=MIN_SUBTITLE_MARGIN_V - 1,
        )

    out_ass = compile_ass_subtitles(
        words=words,
        output_path=tmp_path / "subtitles.ass",
        margin_v=460,
    )
    content = out_ass.read_text(encoding="utf-8")
    assert "PlayResX: 1080" in content
    assert "PlayResY: 1920" in content
    assert ",460,1" in content
    assert "\\an8" not in content
    assert "\\N" not in content
    assert "Dialogue: 0,0:00:00.00,0:00:01.30,ShortsCaption" in content


def test_synthetic_adapters_and_padded_voice_track_are_deterministic(tmp_path: Path) -> None:
    tts = SyntheticTTSAdapter()
    aligner = ProportionalAlignmentAdapter()
    visuals = SyntheticVisualAdapter()
    bgm = SyntheticBGMAdapter()

    wav1 = tts.synthesize(
        text="The hallway lights flickered twice.",
        voice_id="kokoro_af_heart",
        output_path=tmp_path / "s0.wav",
    )
    wav1_dup = tts.synthesize(
        text="The hallway lights flickered twice.",
        voice_id="kokoro_af_heart",
        output_path=tmp_path / "s0_dup.wav",
    )
    assert wav1.sha256_hash == wav1_dup.sha256_hash
    assert wav1.sample_rate_hz == 48_000

    align = aligner.align(
        audio_path=wav1.audio_path,
        transcript_text="The hallway lights flickered twice.",
        output_json_path=tmp_path / "s0_align.json",
    )
    assert len(align.words) == 5
    assert all(w.end_sec > w.start_sec for w in align.words)

    # Padded voice master hits exact target slot duration
    master_wav, master_dur = build_padded_voice_track(
        scene_wav_paths=[wav1.audio_path, wav1_dup.audio_path],
        slot_durations_sec=[3.0, 2.5],
        output_path=tmp_path / "voice_master.wav",
    )
    assert master_dur == pytest.approx(5.5, abs=0.001)
    with wave.open(str(master_wav), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getframerate() == 48_000

    vis = visuals.generate_scene_visual(
        scene_index=0,
        visual_prompt="Dark stairwell",
        width=1080,
        height=1920,
        output_path=tmp_path / "s0.png",
    )
    assert vis.image_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    bgm_res = bgm.generate_bgm(
        mood="dark_tension",
        duration_sec=6.0,
        output_path=tmp_path / "bgm.wav",
    )
    assert bgm_res.duration_sec == pytest.approx(6.0, abs=0.01)
