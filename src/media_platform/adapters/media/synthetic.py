"""Zero-cost deterministic local media adapters for automated testing only.

IMPORTANT: `SyntheticVisualAdapter` generates geometric color-band placeholders (`is_placeholder=True`)
strictly for deterministic unit/CI tests. Production pipelines and CLIs MUST reject placeholders
unless explicitly opted in for automated test harnesses.
"""

from __future__ import annotations

import array
import hashlib
import json
import math
import re
import struct
import wave
import zlib
from pathlib import Path
from typing import Any

from media_platform.core.errors import ValidationGateError
from media_platform.ports.media import (
    AlignmentResult,
    BGMAudioResult,
    SceneVisualResult,
    SpeechSynthesisResult,
    WordTiming,
)

_SAMPLE_RATE_HZ = 48_000
_CHUNK_SIZE = 1024 * 1024
_WORD_RE = re.compile(r"\S+")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_params_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def _write_mono_wav_pcm16(path: Path, samples: array.array[int], sample_rate_hz: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(samples.tobytes())


def _read_wav_duration_sec(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
    if frames <= 0 or rate <= 0:
        msg = f"Invalid or empty WAV audio file: {path}"
        raise ValidationGateError(msg)
    return frames / float(rate)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    body = chunk_type + data
    crc = zlib.crc32(body) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + body + struct.pack(">I", crc)


def _write_deterministic_rgb_png(
    *,
    path: Path,
    width: int,
    height: int,
    seed_bytes: bytes,
) -> None:
    """Write a fast, deterministic non-black noir 24-bit RGB PNG using pure Python stdlib."""
    base_r = 28 + (seed_bytes[0] % 48)
    base_g = 34 + (seed_bytes[1] % 54)
    base_b = 42 + (seed_bytes[2] % 60)
    accent_r = 95 + (seed_bytes[3] % 90)
    accent_g = 65 + (seed_bytes[4] % 80)
    accent_b = 55 + (seed_bytes[5] % 75)

    band_count = 16
    rows_per_band = max(1, height // band_count)
    accent_band = 4 + (seed_bytes[6] % 6)
    stripe_x = (seed_bytes[7] % 5) * (width // 6) + (width // 12)
    stripe_w = max(24, width // 18)

    scanlines = bytearray()
    for band_idx in range(band_count):
        start_y = band_idx * rows_per_band
        end_y = height if band_idx == band_count - 1 else min(height, start_y + rows_per_band)
        if start_y >= height:
            break

        ratio = band_idx / float(max(1, band_count - 1))
        if band_idx == accent_band:
            r, g, b = accent_r, accent_g, accent_b
        else:
            r = min(220, int(base_r + ratio * 38))
            g = min(220, int(base_g + ratio * 34))
            b = min(220, int(base_b + (1.0 - ratio) * 42))

        pixel = bytes((r, g, b))
        row_pixels = bytearray(pixel * width)

        bar_end = min(width, stripe_x + stripe_w)
        bar_pixel = bytes(
            (
                min(235, r + 42),
                min(235, g + 38),
                min(235, b + 34),
            )
        )
        row_pixels[stripe_x * 3 : bar_end * 3] = bar_pixel * (bar_end - stripe_x)

        scanline = b"\x00" + bytes(row_pixels)
        scanlines.extend(scanline * (end_y - start_y))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    compressed = zlib.compress(bytes(scanlines), level=1)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes)


class SyntheticTTSAdapter:
    """Deterministic zero-cost TTS adapter emitting 48 kHz speech-cadence PCM WAV stems."""

    def __init__(self, *, words_per_second: float = 2.65) -> None:
        if words_per_second <= 0.5 or words_per_second > 6.0:
            msg = f"words_per_second must be in (0.5, 6.0], got {words_per_second}."
            raise ValueError(msg)
        self._wps = words_per_second

    def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        cleaned = text.strip()
        words = _WORD_RE.findall(cleaned)
        if not words:
            msg = "Cannot synthesize empty narration text."
            raise ValidationGateError(msg)

        duration_sec = round(max(1.2, len(words) / self._wps), 3)
        total_samples = round(duration_sec * _SAMPLE_RATE_HZ)

        seed = hashlib.sha256(f"{voice_id}:{cleaned}".encode()).digest()
        base_hz = 165.0 + float(seed[0] % 75)
        harmonic_hz = base_hz * 2.02
        syllable_hz = 3.2 + (seed[1] % 20) / 10.0

        one_sec = array.array("h")
        two_pi = 2.0 * math.pi
        amp = 8200.0
        for idx in range(_SAMPLE_RATE_HZ):
            t = idx / float(_SAMPLE_RATE_HZ)
            env = 0.65 + 0.35 * abs(math.sin(two_pi * syllable_hz * t))
            val = env * amp * (
                0.65 * math.sin(two_pi * base_hz * t)
                + 0.35 * math.sin(two_pi * harmonic_hz * t)
            )
            one_sec.append(max(-32767, min(32767, int(val))))

        samples = array.array("h")
        full_secs, rem = divmod(total_samples, _SAMPLE_RATE_HZ)
        for _ in range(full_secs):
            samples.extend(one_sec)
        if rem:
            samples.extend(one_sec[:rem])

        fade_samples = min(720, len(samples) // 4)
        for i in range(fade_samples):
            scale = i / float(max(1, fade_samples))
            samples[i] = int(samples[i] * scale)
            samples[-(i + 1)] = int(samples[-(i + 1)] * scale)

        _write_mono_wav_pcm16(output_path, samples, _SAMPLE_RATE_HZ)
        sha256_hash = _sha256_file(output_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "synthetic_tts_v1",
                "voice_id": voice_id,
                "words_per_second": self._wps,
                "text_sha256": hashlib.sha256(cleaned.encode("utf-8")).hexdigest(),
            }
        )
        return SpeechSynthesisResult(
            audio_path=output_path,
            duration_sec=total_samples / float(_SAMPLE_RATE_HZ),
            sample_rate_hz=_SAMPLE_RATE_HZ,
            sha256_hash=sha256_hash,
            source_provider="local_synthetic_tts",
            model_id=f"synthetic-tts:{voice_id}",
            model_version="1.0",
            params_hash=params_hash,
        )


class ProportionalAlignmentAdapter:
    """Deterministic word-level aligner distributing timestamps across WAV duration by weight."""

    def align(
        self,
        *,
        audio_path: Path,
        transcript_text: str,
        output_json_path: Path,
    ) -> AlignmentResult:
        if not audio_path.is_file():
            msg = f"Cannot align missing audio file: {audio_path}"
            raise FileNotFoundError(msg)

        words = _WORD_RE.findall(transcript_text.strip())
        if not words:
            msg = "Cannot align empty transcript_text."
            raise ValidationGateError(msg)

        duration_sec = _read_wav_duration_sec(audio_path)
        weights = [max(2, len(re.sub(r"[^A-Za-z0-9]", "", w))) for w in words]
        total_weight = float(sum(weights))

        lead_in = min(0.05, duration_sec * 0.05)
        usable = max(0.1, duration_sec - (2.0 * lead_in))
        cursor = lead_in

        timings: list[WordTiming] = []
        for idx, (word, weight) in enumerate(zip(words, weights, strict=True)):
            slot = usable * (weight / total_weight)
            start = round(cursor, 3)
            raw_end = (
                round(lead_in + usable, 3)
                if idx == len(words) - 1
                else round(cursor + max(0.04, slot * 0.94), 3)
            )
            end = max(round(start + 0.03, 3), min(round(duration_sec, 3), raw_end))
            if end <= start:
                end = round(start + 0.01, 3)
            timings.append(WordTiming(word=word, start_sec=start, end_sec=end))
            cursor += slot

        output_json_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "alignment_version": "1.0",
            "duration_sec": round(duration_sec, 3),
            "words": [t.model_dump(mode="json") for t in timings],
        }
        output_json_path.write_text(
            json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )
        sha256_hash = _sha256_file(output_json_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "proportional_alignment_v1",
                "audio_sha256": _sha256_file(audio_path),
                "word_count": len(words),
            }
        )
        return AlignmentResult(
            words=tuple(timings),
            transcript_path=output_json_path,
            sha256_hash=sha256_hash,
            source_provider="local_proportional_aligner",
            model_id="proportional-aligner-v1",
            model_version="1.0",
            params_hash=params_hash,
        )


class SyntheticVisualAdapter:
    """Test-only placeholder visual adapter writing geometric PNG stills (`is_placeholder=True`)."""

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
        _ = (narration_text, camera_motion, target_duration_sec, scene_context)
        cleaned = visual_prompt.strip()
        if not cleaned:
            msg = "visual_prompt must be non-empty."
            raise ValidationGateError(msg)

        seed = hashlib.sha256(f"{scene_index}:{width}x{height}:{cleaned}".encode()).digest()
        _write_deterministic_rgb_png(
            path=output_path,
            width=width,
            height=height,
            seed_bytes=seed,
        )
        sha256_hash = _sha256_file(output_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "synthetic_visual_v1",
                "scene_index": scene_index,
                "width": width,
                "height": height,
                "prompt_sha256": hashlib.sha256(cleaned.encode("utf-8")).hexdigest(),
            }
        )
        return SceneVisualResult(
            scene_index=scene_index,
            image_path=output_path,
            media_type="image",
            width=width,
            height=height,
            sha256_hash=sha256_hash,
            source_provider="local_synthetic_visual",
            model_id="synthetic-noir-png-v1",
            model_version="1.0",
            params_hash=params_hash,
            prompt_used=cleaned,
            provider_asset_id=f"synthetic:{scene_index}",
            is_placeholder=True,
            provider_metadata={"placeholder": True, "warning": "test_only_geometric_placeholder"},
        )


class SyntheticBGMAdapter:
    """Deterministic zero-cost ambient thriller BGM stem generator (48 kHz mono PCM WAV)."""

    def generate_bgm(
        self,
        *,
        mood: str,
        duration_sec: float,
        output_path: Path,
    ) -> BGMAudioResult:
        if duration_sec <= 0.0:
            msg = f"BGM duration_sec must be > 0, got {duration_sec}."
            raise ValidationGateError(msg)

        cleaned_mood = mood.strip().lower() or "dark_tension"
        total_samples = round(duration_sec * _SAMPLE_RATE_HZ)
        seed = hashlib.sha256(cleaned_mood.encode("utf-8")).digest()
        drone_hz = 55.0 + float(seed[0] % 35)
        fifth_hz = drone_hz * 1.5

        one_sec = array.array("h")
        two_pi = 2.0 * math.pi
        amp = 3200.0
        for idx in range(_SAMPLE_RATE_HZ):
            t = idx / float(_SAMPLE_RATE_HZ)
            pulse = 0.7 + 0.3 * math.sin(two_pi * 1.0 * t)
            val = pulse * amp * (
                0.7 * math.sin(two_pi * drone_hz * t) + 0.3 * math.sin(two_pi * fifth_hz * t)
            )
            one_sec.append(max(-32767, min(32767, int(val))))

        samples = array.array("h")
        full_secs, rem = divmod(total_samples, _SAMPLE_RATE_HZ)
        for _ in range(full_secs):
            samples.extend(one_sec)
        if rem:
            samples.extend(one_sec[:rem])

        _write_mono_wav_pcm16(output_path, samples, _SAMPLE_RATE_HZ)
        sha256_hash = _sha256_file(output_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "synthetic_bgm_v1",
                "mood": cleaned_mood,
                "duration_sec": round(duration_sec, 3),
            }
        )
        return BGMAudioResult(
            audio_path=output_path,
            duration_sec=total_samples / float(_SAMPLE_RATE_HZ),
            sample_rate_hz=_SAMPLE_RATE_HZ,
            sha256_hash=sha256_hash,
            source_provider="local_synthetic_bgm",
            model_id=f"synthetic-bgm:{cleaned_mood}",
            model_version="1.0",
            params_hash=params_hash,
        )
