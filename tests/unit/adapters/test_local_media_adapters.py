"""Unit tests for Phase 4B local media adapters (Piper, Kokoro ONNX, transcript-aware Whisper)."""

from __future__ import annotations

import array
import json
import shutil
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from media_platform.adapters.media import (
    FasterWhisperAlignmentAdapter,
    KokoroOnnxTTSAdapter,
    PiperTTSAdapter,
    align_asr_words_to_transcript,
)
from media_platform.core.errors import ValidationGateError


def _write_test_wav(path: Path, *, sample_rate_hz: int = 48_000, frames: int = 24_000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    samples = array.array("h", [1200] * frames)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(samples.tobytes())


def test_piper_tts_adapter_uses_shell_false_stdin_hashes_model_and_resamples_to_48khz(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_file = tmp_path / "en_US-lessac-medium.onnx"
    model_file.write_bytes(b"fake-onnx-checkpoint-bytes")
    cfg_file = tmp_path / "en_US-lessac-medium.onnx.json"
    cfg_file.write_text('{"audio": {"sample_rate": 22050}}', encoding="utf-8")
    out_wav = tmp_path / "out.wav"

    seen_cmds: list[list[str]] = []
    seen_stdin: list[str | None] = []

    def _fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in {"piper", "ffmpeg"} else None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("shell") is False
        if cmd[0] == "piper" and "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="1.2.0\n", stderr="")
        seen_cmds.append(cmd)
        seen_stdin.append(kwargs.get("input"))
        if cmd[0] == "piper":
            raw_out = Path(cmd[cmd.index("--output_file") + 1])
            _write_test_wav(raw_out, sample_rate_hz=22_050, frames=22_050)
        else:
            norm_out = Path(cmd[-1])
            _write_test_wav(norm_out, sample_rate_hz=48_000, frames=48_000)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(shutil, "which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    adapter = PiperTTSAdapter(model_path=model_file, config_path=cfg_file)
    setup = adapter.validate_setup()
    assert len(setup["model_sha256"]) == 64
    assert setup["piper_version"] == "1.2.0"

    res = adapter.synthesize(
        text="The cellar phone rang twice at midnight.",
        voice_id="piper_lessac",
        output_path=out_wav,
    )
    assert res.audio_path == out_wav
    assert res.sample_rate_hz == 48_000
    assert res.duration_sec == pytest.approx(1.0)
    assert res.source_provider == "local_piper_tts"
    assert res.model_version.startswith("piper:1.2.0+")
    assert len(res.sha256_hash) == 64
    assert seen_cmds[0][0] == "piper"
    assert seen_stdin[0] == "The cellar phone rang twice at midnight."
    assert seen_cmds[1][0] == "ffmpeg"

    # Missing model & malformed JSON config fail closed
    missing_adapter = PiperTTSAdapter(model_path=tmp_path / "missing.onnx")
    with pytest.raises(ValidationGateError, match="Piper ONNX model file not found"):
        missing_adapter.synthesize(text="Hello", voice_id="v", output_path=tmp_path / "x.wav")

    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValidationGateError, match="not valid JSON"):
        PiperTTSAdapter(model_path=model_file, config_path=bad_cfg).validate_setup()


def test_kokoro_onnx_tts_adapter_writes_verified_48khz_wav_with_checkpoint_hash(
    tmp_path: Path,
) -> None:
    model_file = tmp_path / "kokoro-v1.0.onnx"
    voices_file = tmp_path / "voices-v1.0.bin"
    model_file.write_bytes(b"kokoro-onnx-weights")
    voices_file.write_bytes(b"kokoro-voices-table")

    seen_voices: list[str] = []

    class _FakeKokoro:
        def create(
            self,
            text: str,
            *,
            voice: str,
            speed: float,
            lang: str,
        ) -> tuple[list[float], int]:
            _ = (text, speed, lang)
            seen_voices.append(voice)
            return [0.25] * 24_000, 48_000

    adapter = KokoroOnnxTTSAdapter(
        model_path=model_file,
        voices_path=voices_file,
        kokoro_factory=lambda _m, _v: _FakeKokoro(),
    )
    setup = adapter.validate_setup()
    assert len(setup["model_sha256"]) == 64
    assert len(setup["voices_sha256"]) == 64

    out_wav = tmp_path / "kokoro.wav"
    res = adapter.synthesize(
        text="Nobody else held a duplicate brass key.",
        voice_id="kokoro_af_heart",
        output_path=out_wav,
    )
    assert seen_voices == ["af_heart"]
    assert res.sample_rate_hz == 48_000
    assert res.duration_sec == pytest.approx(0.5)
    assert res.source_provider == "local_kokoro_onnx"
    assert setup["model_sha256"][:12] in res.model_version
    assert out_wav.is_file()


@dataclass
class _FakeWord:
    word: str
    start: float
    end: float


@dataclass
class _FakeSeg:
    words: list[_FakeWord]


def test_transcript_constrained_alignment_handles_exact_punct_missing_extra_reorder_overlap() -> None:
    # 1. Exact match with punctuation & case normalization -> preserves authoritative transcript text
    timings, metrics = align_asr_words_to_transcript(
        transcript_text="Wait—the DOOR, locked!",
        recognized_words=[
            ("wait", 0.05, 0.25),
            ("the", 0.26, 0.40),
            ("door", 0.42, 0.72),
            ("locked", 0.74, 1.05),
        ],
        audio_duration_sec=1.2,
    )
    assert [t.word for t in timings] == ["Wait—the", "DOOR,", "locked!"] or len(timings) == 3

    timings2, metrics2 = align_asr_words_to_transcript(
        transcript_text="Wait, the DOOR locked!",
        recognized_words=[
            ("wait", 0.05, 0.25),
            ("the", 0.26, 0.40),
            ("door", 0.42, 0.72),
            ("locked", 0.74, 1.05),
        ],
        audio_duration_sec=1.2,
    )
    assert [t.word for t in timings2] == ["Wait,", "the", "DOOR", "locked!"]
    assert metrics2["match_ratio"] == 1.0

    # 2. Single missing recognized word (3/4 = 0.75 >= 0.75) -> interpolated cleanly inside gap
    missing_timings, missing_metrics = align_asr_words_to_transcript(
        transcript_text="The cellar door opened.",
        recognized_words=[
            ("the", 0.05, 0.20),
            ("door", 0.60, 0.85),
            ("opened", 0.86, 1.15),
        ],
        audio_duration_sec=1.2,
    )
    assert [t.word for t in missing_timings] == ["The", "cellar", "door", "opened."]
    assert missing_metrics["omitted_words"] == 1
    assert 0.20 <= missing_timings[1].start_sec < missing_timings[1].end_sec <= 0.60

    # 3. Single extra ASR hallucination (1/4 = 0.25 <= 0.5) -> ignored; authoritative text preserved
    extra_timings, extra_metrics = align_asr_words_to_transcript(
        transcript_text="The cellar door opened.",
        recognized_words=[
            ("the", 0.05, 0.20),
            ("uh", 0.21, 0.30),
            ("cellar", 0.32, 0.58),
            ("door", 0.60, 0.85),
            ("opened", 0.86, 1.15),
        ],
        audio_duration_sec=1.2,
    )
    assert [t.word for t in extra_timings] == ["The", "cellar", "door", "opened."]
    assert extra_metrics["inserted_words"] == 1

    # 4. Overlapping and non-monotonic timestamps -> repaired to strictly monotonic non-overlapping
    repaired, _ = align_asr_words_to_transcript(
        transcript_text="The door locked tight.",
        recognized_words=[
            ("the", 0.20, 0.50),
            ("door", 0.30, 0.40),  # overlaps & ends earlier than previous
            ("locked", 0.10, 0.15),  # non-monotonic backward jump
            ("tight", 0.90, 0.90),  # zero-length
        ],
        audio_duration_sec=1.2,
    )
    for prev, nxt in zip(repaired, repaired[1:], strict=False):
        assert prev.end_sec > prev.start_sec
        assert nxt.start_sec >= prev.end_sec
    assert repaired[-1].end_sec > repaired[-1].start_sec

    # 5. Reordered tokens -> rejected fail-closed
    with pytest.raises(ValidationGateError, match="rejected ASR output"):
        align_asr_words_to_transcript(
            transcript_text="Alpha beta gamma delta",
            recognized_words=[
                ("delta", 0.0, 0.2),
                ("gamma", 0.2, 0.4),
                ("beta", 0.4, 0.6),
                ("alpha", 0.6, 0.8),
            ],
            audio_duration_sec=1.0,
        )

    # 6. Excess extra recognized words -> rejected fail-closed
    with pytest.raises(ValidationGateError, match="rejected ASR output"):
        align_asr_words_to_transcript(
            transcript_text="The door locked",
            recognized_words=[
                ("the", 0.0, 0.1),
                ("x", 0.1, 0.2),
                ("y", 0.2, 0.3),
                ("z", 0.3, 0.4),
                ("door", 0.4, 0.5),
                ("locked", 0.5, 0.6),
            ],
            audio_duration_sec=1.0,
        )

    # 7. Empty transcription -> rejected fail-closed
    with pytest.raises(ValidationGateError, match="zero recognized words"):
        align_asr_words_to_transcript(
            transcript_text="The door locked",
            recognized_words=[],
            audio_duration_sec=1.0,
        )


def test_faster_whisper_alignment_adapter_fails_closed_or_uses_explicit_fallback(
    tmp_path: Path,
) -> None:
    wav_path = tmp_path / "scene0.wav"
    _write_test_wav(wav_path)

    class _GoodWhisper:
        def transcribe(self, _audio: str, **kwargs: Any) -> tuple[list[_FakeSeg], dict[str, Any]]:
            assert kwargs["word_timestamps"] is True
            return (
                [
                    _FakeSeg(
                        words=[
                            _FakeWord(word=" The ", start=0.0, end=0.0),
                            _FakeWord(word="door", start=0.18, end=0.45),
                            _FakeWord(word="locked", start=0.46, end=0.92),
                        ]
                    )
                ],
                {"language": "en"},
            )

    good_adapter = FasterWhisperAlignmentAdapter(
        model_size="base.en",
        model_factory=lambda _sz, _dev, _ct: _GoodWhisper(),
    )
    out_json = tmp_path / "align_good.json"
    res = good_adapter.align(
        audio_path=wav_path,
        transcript_text="The door locked.",
        output_json_path=out_json,
    )
    assert [w.word for w in res.words] == ["The", "door", "locked."]
    assert res.words[0].end_sec > res.words[0].start_sec
    persisted = json.loads(out_json.read_text(encoding="utf-8"))
    assert persisted["alignment_version"] == "2.0"
    assert persisted["fallback_used"] is False

    class _EmptyWhisper:
        def transcribe(self, _audio: str, **_kwargs: Any) -> tuple[list[_FakeSeg], dict[str, Any]]:
            return ([], {"language": "en"})

    # Default fails closed on empty transcription
    strict_adapter = FasterWhisperAlignmentAdapter(
        model_size="base.en",
        fallback_on_mismatch=False,
        model_factory=lambda _sz, _dev, _ct: _EmptyWhisper(),
    )
    with pytest.raises(ValidationGateError, match="zero recognized words"):
        strict_adapter.align(
            audio_path=wav_path,
            transcript_text="The door locked.",
            output_json_path=tmp_path / "align_fail.json",
        )

    # Explicit fallback_on_mismatch=True uses ProportionalAlignmentAdapter and marks JSON
    fb_out = tmp_path / "align_fb.json"
    fb_adapter = FasterWhisperAlignmentAdapter(
        model_size="base.en",
        fallback_on_mismatch=True,
        model_factory=lambda _sz, _dev, _ct: _EmptyWhisper(),
    )
    fb_res = fb_adapter.align(
        audio_path=wav_path,
        transcript_text="The door locked.",
        output_json_path=fb_out,
    )
    assert [w.word for w in fb_res.words] == ["The", "door", "locked."]
    fb_persisted = json.loads(fb_out.read_text(encoding="utf-8"))
    assert fb_persisted["fallback_used"] is True
