"""Zero-dependency deterministic local media adapters for $0.00 testing and reproducible demos.

Produces real, standards-compliant 48 kHz mono PCM WAV files and 9:16 RGB PNG images using only
the Python standard library (`wave`, `math`, `struct`, `zlib`, `hashlib`), obeying all
`media_platform.ports.media` Protocols so FFmpeg, `ffprobe`, `ebur128`, `blackdetect`, and
`silencedetect` can run end-to-end without external model downloads or paid API calls.
"""

from __future__ import annotations

import array
import hashlib
import math
import re
import struct
import wave
import zlib
from pathlib import Path

from media_platform.ports.media import (
    AlignmentResult,
    BGMAsset,
    BGMRequest,
    SceneAudioAsset,
    SceneVisualAsset,
    TTSRequest,
    VisualRequest,
    WordTimestamp,
    canonical_params_hash,
)

_WORD_RE = re.compile(r"\S+")
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _write_deterministic_png(
    output_path: Path,
    *,
    width: int,
    height: int,
    seed_bytes: bytes,
) -> None:
    """Write a valid RGB PNG with a dark-noir vertical gradient and subtle horizon accent band.

    Guarantees non-black luminance across the entire frame so FFmpeg `blackdetect` never triggers.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    accent_r = 48 + (seed_bytes[0] % 70)
    accent_g = 52 + (seed_bytes[1] % 60)
    accent_b = 76 + (seed_bytes[2] % 95)

    # Build RGB scanlines quickly using repeated row buffers.
    rows = bytearray()
    band_start = int(height * 0.34)
    band_end = int(height * 0.56)
    for y in range(height):
        t = y / max(1, height - 1)
        base_r = int(28 + t * accent_r * 0.65)
        base_g = int(32 + t * accent_g * 0.65)
        base_b = int(44 + t * accent_b * 0.8)
        if band_start <= y <= band_end:
            glow = math.sin(((y - band_start) / max(1, band_end - band_start)) * math.pi)
            base_r = min(235, int(base_r + glow * 55))
            base_g = min(235, int(base_g + glow * 45))
            base_b = min(245, int(base_b + glow * 65))
        pixel = bytes((base_r, base_g, base_b))
        rows.append(0)  # Filter type 0 (None)
        rows.extend(pixel * width)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=1)
    png_bytes = (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )
    output_path.write_bytes(png_bytes)


def _write_pcm16_wav(
    output_path: Path,
    *,
    samples: array.array[int],
    sample_rate_hz: int,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(samples.tobytes())


class DeterministicTTSAdapter:
    """Synthesizes deterministic speech-cadence WAV audio obeying `TTSProviderPort`."""

    def __init__(self, *, words_per_second: float = 2.6) -> None:
        if words_per_second <= 0.0:
            msg = "words_per_second must be > 0."
            raise ValueError(msg)
        self._words_per_second = words_per_second

    def synthesize(self, request: TTSRequest, output_path: Path) -> SceneAudioAsset:
        words = _WORD_RE.findall(request.text) or ["narration"]
        raw_duration = max(request.min_duration_sec, len(words) / self._words_per_second)
        duration_sec = round(raw_duration, 3)

        sr = request.sample_rate_hz
        total_samples = max(sr // 2, int(round(duration_sec * sr)))
        actual_duration = total_samples / sr

        seed = hashlib.sha256(f"{request.voice_id}:{request.text}".encode()).digest()
        base_freq = 155.0 + (seed[0] % 65)

        samples = array.array("h", [0] * total_samples)
        slot_len = max(1, total_samples // len(words))
        two_pi = 2.0 * math.pi
        inv_sr = 1.0 / sr

        for w_idx, word in enumerate(words):
            start_i = w_idx * slot_len
            end_i = total_samples if w_idx == len(words) - 1 else min(total_samples, start_i + slot_len)
            span = max(1, end_i - start_i)
            # Keep soft continuous cadence (envelope floor 0.25) so silencedetect stays clean.
            w_hash = hashlib.sha256(word.lower().encode("utf-8")).digest()
            freq1 = base_freq + (w_hash[0] % 55)
            freq2 = freq1 * 1.98
            for local_i in range(span):
                idx = start_i + local_i
                t = idx * inv_sr
                phase = local_i / span
                env = 0.28 + 0.62 * math.sin(phase * math.pi)
                wave_val = 0.65 * math.sin(two_pi * freq1 * t) + 0.35 * math.sin(
                    two_pi * freq2 * t
                )
                samples[idx] = int(max(-30000, min(30000, wave_val * env * 12500.0)))

        _write_pcm16_wav(output_path, samples=samples, sample_rate_hz=sr)
        sha = _sha256_file(output_path)
        params_hash = canonical_params_hash(
            {
                "voice_id": request.voice_id,
                "text": request.text,
                "sample_rate_hz": sr,
                "min_duration_sec": request.min_duration_sec,
                "words_per_second": self._words_per_second,
            }
        )
        return SceneAudioAsset(
            scene_index=request.scene_index,
            audio_path=output_path,
            duration_sec=actual_duration,
            sample_rate_hz=sr,
            sha256_hash=sha,
            source_provider="deterministic_local_tts",
            model_id=f"synth-voice-{request.voice_id}",
            model_version="1.0",
            params_hash=params_hash,
        )


class DeterministicAlignmentAdapter:
    """Proportional character-weighted word aligner obeying `ForcedAlignmentPort`."""

    def align(
        self,
        *,
        audio_path: Path,
        transcript: str,
        duration_sec: float,
    ) -> AlignmentResult:
        if not audio_path.is_file():
            msg = f"Cannot align missing audio file: {audio_path}"
            raise FileNotFoundError(msg)
        if duration_sec <= 0.0:
            msg = "duration_sec must be > 0 for alignment."
            raise ValueError(msg)

        words = _WORD_RE.findall(transcript.strip()) or ["..."]
        weights = [max(2, len(w)) for w in words]
        total_weight = float(sum(weights))

        # Leave small lead-in/lead-out padding while guaranteeing strictly increasing bounds.
        pad = min(0.04, duration_sec * 0.02)
        usable = max(0.05, duration_sec - 2.0 * pad)
        cursor = pad
        aligned: list[WordTimestamp] = []

        for idx, (word, weight) in enumerate(zip(words, weights, strict=True)):
            seg_len = usable * (weight / total_weight)
            end = (duration_sec - pad) if idx == len(words) - 1 else min(duration_sec - pad, cursor + seg_len)
            if end <= cursor:
                end = cursor + 0.01
            aligned.append(
                WordTimestamp(
                    word=word,
                    start_sec=round(cursor, 4),
                    end_sec=round(end, 4),
                    confidence=0.99,
                )
            )
            cursor = end

        params_hash = canonical_params_hash(
            {
                "transcript": transcript,
                "duration_sec": round(duration_sec, 4),
                "audio_sha256": _sha256_file(audio_path),
            }
        )
        return AlignmentResult(
            words=tuple(aligned),
            source_provider="deterministic_local_aligner",
            model_id="char-weighted-aligner-v1",
            model_version="1.0",
            params_hash=params_hash,
        )


class DeterministicVisualAdapter:
    """Generates deterministic 9:16 noir gradient PNG frames obeying `VisualGeneratorPort`."""

    def generate_scene_image(self, request: VisualRequest, output_path: Path) -> SceneVisualAsset:
        seed_input = f"{request.scene_index}:{request.seed}:{request.prompt}".encode()
        seed_bytes = hashlib.sha256(seed_input).digest()
        _write_deterministic_png(
            output_path,
            width=request.width,
            height=request.height,
            seed_bytes=seed_bytes,
        )
        sha = _sha256_file(output_path)
        params_hash = canonical_params_hash(
            {
                "scene_index": request.scene_index,
                "prompt": request.prompt,
                "width": request.width,
                "height": request.height,
                "seed": request.seed,
            }
        )
        return SceneVisualAsset(
            scene_index=request.scene_index,
            image_path=output_path,
            width=request.width,
            height=request.height,
            sha256_hash=sha,
            source_provider="deterministic_local_visual",
            model_id="noir-gradient-png-v1",
            model_version="1.0",
            params_hash=params_hash,
        )


class DeterministicBGMAdapter:
    """Synthesizes a soft atmospheric thriller drone bed obeying `BGMProviderPort`."""

    def provide_bgm(self, request: BGMRequest, output_path: Path) -> BGMAsset:
        sr = request.sample_rate_hz
        total_samples = max(sr, int(math.ceil(request.duration_sec * sr)))
        actual_duration = total_samples / sr

        seed = hashlib.sha256(request.mood.strip().lower().encode("utf-8")).digest()
        root_hz = 65.0 + (seed[0] % 25)
        fifth_hz = root_hz * 1.5
        two_pi = 2.0 * math.pi
        inv_sr = 1.0 / sr

        samples = array.array("h", [0] * total_samples)
        for i in range(total_samples):
            t = i * inv_sr
            lfo = 0.75 + 0.25 * math.sin(two_pi * 0.22 * t)
            val = (
                0.6 * math.sin(two_pi * root_hz * t) + 0.4 * math.sin(two_pi * fifth_hz * t)
            ) * lfo
            samples[i] = int(max(-24000, min(24000, val * 4200.0)))

        _write_pcm16_wav(output_path, samples=samples, sample_rate_hz=sr)
        sha = _sha256_file(output_path)
        params_hash = canonical_params_hash(
            {
                "mood": request.mood,
                "duration_sec": round(request.duration_sec, 3),
                "sample_rate_hz": sr,
            }
        )
        return BGMAsset(
            audio_path=output_path,
            duration_sec=actual_duration,
            sample_rate_hz=sr,
            sha256_hash=sha,
            source_provider="deterministic_local_bgm",
            model_id=f"ambient-drone-{request.mood}",
            model_version="1.0",
            params_hash=params_hash,
        )
