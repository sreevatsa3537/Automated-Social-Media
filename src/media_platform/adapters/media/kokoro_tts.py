"""Local Kokoro-82M ONNX TTS adapter obeying TTSProviderPort & ConfigurableTTSProviderPort."""

from __future__ import annotations

import array
import hashlib
import importlib
import importlib.metadata
import json
import subprocess
import uuid
import wave
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from media_platform.contracts.production_package import NarratorVoiceConfig
from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.ports.media import SpeechSynthesisResult

logger = get_logger(__name__)

_TARGET_SAMPLE_RATE_HZ = 48_000
_CHUNK_SIZE = 1024 * 1024
_ACCEPTED_PROVIDER_NAMES = frozenset({"", "configured", "kokoro", "local_kokoro_onnx"})

KokoroFactory = Callable[[str, str], Any]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_params_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(raw).hexdigest()


def _float_samples_to_pcm16_wav(samples: Sequence[float], sample_rate_hz: int, path: Path) -> None:
    pcm = array.array("h")
    for sample in samples:
        clamped = max(-1.0, min(1.0, float(sample)))
        pcm.append(round(clamped * 32767.0))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(pcm.tobytes())


def _read_wav_info(path: Path) -> tuple[float, int]:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
    if frames <= 0 or rate <= 0:
        msg = f"Kokoro produced empty or invalid WAV file: {path}"
        raise ValidationGateError(msg)
    return frames / float(rate), rate


def _detect_package_version(dist_name: str, *, fallback: str = "uninstalled") -> str:
    try:
        return importlib.metadata.version(dist_name)[:24]
    except importlib.metadata.PackageNotFoundError:
        return fallback


class KokoroOnnxTTSAdapter:
    """Offline Kokoro-82M ONNX adapter outputting 48 kHz mono 16-bit PCM WAV stems."""

    def __init__(
        self,
        *,
        model_path: Path,
        voices_path: Path,
        lang: str = "en-us",
        speed: float = 1.0,
        ffmpeg_bin: str = "ffmpeg",
        timeout_sec: int = 120,
        kokoro_factory: KokoroFactory | None = None,
    ) -> None:
        if speed <= 0.4 or speed > 2.0:
            msg = f"Kokoro speed must be in (0.4, 2.0], got {speed}."
            raise ValueError(msg)
        self._model_path = model_path.resolve()
        self._voices_path = voices_path.resolve()
        self._lang = lang.strip() or "en-us"
        self._speed = speed
        self._ffmpeg_bin = ffmpeg_bin
        self._timeout_sec = timeout_sec
        self._kokoro_factory = kokoro_factory
        self._instance: Any | None = None
        self._cached_model_sha256: str | None = None
        self._cached_voices_sha256: str | None = None
        self._cached_lib_version: str | None = None

    def validate_setup(self) -> dict[str, str]:
        """Validate ONNX model, voices bundle, and hash checkpoints for provenance."""
        if not self._model_path.is_file():
            msg = f"Kokoro ONNX model not found: {self._model_path}"
            raise ValidationGateError(msg)
        if self._model_path.suffix.lower() != ".onnx":
            msg = f"Kokoro model checkpoint must be an .onnx file, got: {self._model_path.name}"
            raise ValidationGateError(msg)
        if not self._voices_path.is_file():
            msg = f"Kokoro voices bundle not found: {self._voices_path}"
            raise ValidationGateError(msg)

        if self._cached_model_sha256 is None:
            self._cached_model_sha256 = _sha256_file(self._model_path)
        if self._cached_voices_sha256 is None:
            self._cached_voices_sha256 = _sha256_file(self._voices_path)
        if self._cached_lib_version is None:
            self._cached_lib_version = _detect_package_version(
                "kokoro-onnx",
                fallback="injected" if self._kokoro_factory is not None else "uninstalled",
            )
        return {
            "model_sha256": self._cached_model_sha256,
            "voices_sha256": self._cached_voices_sha256,
            "library_version": self._cached_lib_version,
        }

    def _get_kokoro(self) -> Any:
        if self._instance is not None:
            return self._instance
        self.validate_setup()

        if self._kokoro_factory is not None:
            self._instance = self._kokoro_factory(str(self._model_path), str(self._voices_path))
            return self._instance

        try:
            mod = importlib.import_module("kokoro_onnx")
        except ImportError as exc:
            msg = (
                "Optional dependency 'kokoro-onnx' is not installed. "
                "Install it in your worker environment to enable KokoroOnnxTTSAdapter."
            )
            raise ValidationGateError(msg) from exc

        kokoro_cls = getattr(mod, "Kokoro", None)
        if kokoro_cls is None:
            msg = "Installed 'kokoro_onnx' package does not expose a Kokoro class."
            raise ValidationGateError(msg)
        self._instance = kokoro_cls(str(self._model_path), str(self._voices_path))
        return self._instance

    def _normalize_voice_id(self, voice_id: str) -> str:
        cleaned = voice_id.strip()
        if cleaned.startswith("kokoro_"):
            return cleaned.removeprefix("kokoro_")
        return cleaned

    def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        """Synthesize narration via Kokoro ONNX and normalize output to 48 kHz mono PCM WAV."""
        cleaned = text.strip()
        if not cleaned:
            msg = "Cannot synthesize empty narration text with KokoroOnnxTTSAdapter."
            raise ValidationGateError(msg)

        meta = self.validate_setup()
        kokoro = self._get_kokoro()
        kokoro_voice = self._normalize_voice_id(voice_id)
        samples_raw, sr_raw = kokoro.create(
            cleaned,
            voice=kokoro_voice,
            speed=self._speed,
            lang=self._lang,
        )
        src_rate = int(sr_raw)
        samples_list: list[float] = (
            list(samples_raw.tolist()) if hasattr(samples_raw, "tolist") else list(samples_raw)
        )
        if not samples_list or src_rate < 8000:
            msg = "Kokoro synthesis returned empty audio or invalid sample rate."
            raise ValidationGateError(msg)

        output_path.parent.mkdir(parents=True, exist_ok=True)
        suffix = uuid.uuid4().hex[:10]
        raw_wav = output_path.with_name(f".{output_path.name}.{suffix}.raw.wav")
        norm_wav = output_path.with_name(f".{output_path.name}.{suffix}.48k.wav")
        try:
            _float_samples_to_pcm16_wav(samples_list, src_rate, raw_wav)
            if src_rate == _TARGET_SAMPLE_RATE_HZ:
                raw_wav.replace(output_path)
            else:
                cmd = [
                    self._ffmpeg_bin,
                    "-hide_banner",
                    "-y",
                    "-i",
                    str(raw_wav),
                    "-ar",
                    str(_TARGET_SAMPLE_RATE_HZ),
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    str(norm_wav),
                ]
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=self._timeout_sec,
                    shell=False,
                    check=False,
                )
                if res.returncode != 0 or not norm_wav.is_file():
                    msg = (
                        f"FFmpeg 48kHz resample failed for Kokoro WAV (exit={res.returncode}): "
                        f"{res.stderr[-600:]}"
                    )
                    raise ValidationGateError(msg)
                norm_wav.replace(output_path)
        finally:
            raw_wav.unlink(missing_ok=True)
            norm_wav.unlink(missing_ok=True)

        duration_sec, sample_rate_hz = _read_wav_info(output_path)
        sha256_hash = _sha256_file(output_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "kokoro_onnx_v2",
                "library_version": meta["library_version"],
                "model_name": self._model_path.name,
                "model_sha256": meta["model_sha256"],
                "voices_sha256": meta["voices_sha256"],
                "voice_id": kokoro_voice,
                "lang": self._lang,
                "speed": self._speed,
                "text_sha256": hashlib.sha256(cleaned.encode()).hexdigest(),
            }
        )
        model_version = f"kokoro:{meta['library_version']}+{meta['model_sha256'][:12]}"[:64]
        logger.info(
            "kokoro_tts_synthesized",
            voice_id=kokoro_voice,
            model_sha256=meta["model_sha256"][:12],
            duration_sec=round(duration_sec, 3),
        )
        return SpeechSynthesisResult(
            audio_path=output_path,
            duration_sec=duration_sec,
            sample_rate_hz=sample_rate_hz,
            sha256_hash=sha256_hash,
            source_provider="local_kokoro_onnx",
            model_id=self._model_path.stem[:128],
            model_version=model_version,
            params_hash=params_hash,
            voice_profile_id=kokoro_voice,
            generation_params={
                "tts_provider": "kokoro",
                "speed": self._speed,
                "lang": self._lang,
            },
        )

    def synthesize_with_config(
        self,
        *,
        text: str,
        voice_config: NarratorVoiceConfig,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        """Synthesize honoring persisted `NarratorVoiceConfig` and blocking provider mismatch."""
        provider_norm = voice_config.tts_provider.strip().lower()
        if provider_norm not in _ACCEPTED_PROVIDER_NAMES:
            msg = (
                f"NarratorVoiceConfig tts_provider='{voice_config.tts_provider}' is incompatible "
                "with KokoroOnnxTTSAdapter."
            )
            raise ValidationGateError(
                msg,
                context={"requested_provider": provider_norm, "active_provider": "kokoro"},
            )
        return self.synthesize(
            text=text,
            voice_id=voice_config.voice_profile_id,
            output_path=output_path,
        )
