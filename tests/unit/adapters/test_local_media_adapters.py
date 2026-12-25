"""Unit tests for Phase 4B local media adapters (Piper, Kokoro ONNX, faster-whisper)."""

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


def test_piper_tts_adapter_uses_shell_false_stdin_and_resamples_to_48khz(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_file = tmp_path / "en_US-lessac-medium.onnx"
    model_file.write_bytes(b"fake-onnx")
    out_wav = tmp_path / "out.wav"

    seen_cmds: list[list[str]] = []
    seen_stdin: list[str | None] = []

    def _fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in {"piper", "ffmpeg"} else None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("shell") is False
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

    adapter = PiperTTSAdapter(model_path=model_file)
    res = adapter.synthesize(
        text="The cellar phone rang twice at midnight.",
        voice_id="piper_lessac",
        output_path=out_wav,
    )
    assert res.audio_path == out_wav
    assert res.sample_rate_hz == 48_000
    assert res.duration_sec == pytest.approx(1.0)
    assert res.source_provider == "local_piper_tts"
    assert len(res.sha256_hash) == 64
    assert seen_cmds[0][0] == "piper"
    assert seen_stdin[0] == "The cellar phone rang twice at midnight."
    assert seen_cmds[1][0] == "ffmpeg"

    # Missing model fails closed with clear ValidationGateError
    missing_adapter = PiperTTSAdapter(model_path=tmp_path / "missing.onnx")
    with pytest.raises(ValidationGateError, match="Piper ONNX model file not found"):
        missing_adapter.synthesize(text="Hello", voice_id="v", output_path=tmp_path / "x.wav")


def test_kokoro_onnx_tts_adapter_writes_verified_48khz_wav(tmp_path: Path) -> None:
    model_file = tmp_path / "kokoro-v1.0.onnx"
    voices_file = tmp_path / "voices-v1.0.bin"
    model_file.write_bytes(b"onnx")
    voices_file.write_bytes(b"voices")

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
            # Emit 0.5s already at 48 kHz so no external ffmpeg call is needed in unit test
            return [0.25] * 24_000, 48_000

    adapter = KokoroOnnxTTSAdapter(
        model_path=model_file,
        voices_path=voices_file,
        kokoro_factory=lambda _m, _v: _FakeKokoro(),
    )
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
    assert out_wav.is_file()


def test_faster_whisper_alignment_adapter_extracts_monotonic_word_timings(tmp_path: Path) -> None:
    wav_path = tmp_path / "scene0.wav"
    _write_test_wav(wav_path)
    out_json = tmp_path / "align.json"

    @dataclass
    class _FakeWord:
        word: str
        start: float
        end: float

    @dataclass
    class _FakeSeg:
        words: list[_FakeWord]

    class _FakeWhisperModel:
        def transcribe(self, _audio: str, **kwargs: Any) -> tuple[list[_FakeSeg], dict[str, Any]]:
            assert kwargs["word_timestamps"] is True
            return (
                [
                    _FakeSeg(
                        words=[
                            _FakeWord(word=" The ", start=0.0, end=0.0),  # 0-length repaired
                            _FakeWord(word="door", start=0.18, end=0.45),
                            _FakeWord(word="locked.", start=0.46, end=0.92),
                        ]
                    )
                ],
                {"language": "en"},
            )

    adapter = FasterWhisperAlignmentAdapter(
        model_size="base.en",
        model_factory=lambda _sz, _dev, _ct: _FakeWhisperModel(),
    )
    res = adapter.align(
        audio_path=wav_path,
        transcript_text="The door locked.",
        output_json_path=out_json,
    )
    assert len(res.words) == 3
    assert res.words[0].word == "The"
    assert res.words[0].end_sec > res.words[0].start_sec
    assert res.words[2].word == "locked."
    assert res.source_provider == "local_faster_whisper"
    persisted = json.loads(out_json.read_text(encoding="utf-8"))
    assert len(persisted["words"]) == 3
