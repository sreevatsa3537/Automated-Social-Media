"""Local Piper ONNX CLI adapter obeying TTSProviderPort & ConfigurableTTSProviderPort."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any

from media_platform.contracts.production_package import NarratorVoiceConfig
from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.ports.media import SpeechSynthesisResult

logger = get_logger(__name__)

_TARGET_SAMPLE_RATE_HZ = 48_000
_CHUNK_SIZE = 1024 * 1024
_ACCEPTED_PROVIDER_NAMES = frozenset({"", "configured", "piper", "local_piper_tts"})


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_params_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(raw).hexdigest()


def _read_wav_info(path: Path) -> tuple[float, int]:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
    if frames <= 0 or rate <= 0:
        msg = f"Piper produced empty or invalid WAV file: {path}"
        raise ValidationGateError(msg)
    return frames / float(rate), rate


class PiperTTSAdapter:
    """Offline neural TTS adapter wrapping the local `piper` CLI binary with 48 kHz normalization."""

    def __init__(
        self,
        *,
        model_path: Path,
        config_path: Path | None = None,
        piper_bin: str = "piper",
        ffmpeg_bin: str = "ffmpeg",
        length_scale: float = 1.0,
        timeout_sec: int = 120,
    ) -> None:
        if length_scale <= 0.2 or length_scale > 3.0:
            msg = f"length_scale must be in (0.2, 3.0], got {length_scale}."
            raise ValueError(msg)
        self._model_path = model_path.resolve()
        self._config_path = config_path.resolve() if config_path is not None else None
        self._piper_bin = piper_bin
        self._ffmpeg_bin = ffmpeg_bin
        self._length_scale = length_scale
        self._timeout_sec = timeout_sec
        self._cached_model_sha256: str | None = None
        self._cached_piper_version: str | None = None

    def validate_setup(self) -> dict[str, str]:
        """Verify model checkpoint, optional JSON config, and `piper` binary availability."""
        if not self._model_path.is_file():
            msg = f"Piper ONNX model file not found: {self._model_path}"
            raise ValidationGateError(msg)
        if self._model_path.suffix.lower() != ".onnx":
            msg = f"Piper model checkpoint must be an .onnx file, got: {self._model_path.name}"
            raise ValidationGateError(msg)
        if self._config_path is not None:
            if not self._config_path.is_file():
                msg = f"Piper model config file not found: {self._config_path}"
                raise ValidationGateError(msg)
            try:
                loaded_cfg = json.loads(self._config_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                msg = f"Piper config file is not valid JSON: {self._config_path}"
                raise ValidationGateError(msg) from exc
            if not isinstance(loaded_cfg, dict):
                msg = f"Piper config root must be a JSON object: {self._config_path}"
                raise ValidationGateError(msg)
        if shutil.which(self._piper_bin) is None:
            msg = (
                f"Piper executable '{self._piper_bin}' not found on PATH. "
                "Install piper-tts or pass an explicit piper_bin path."
            )
            raise ValidationGateError(msg)

        if self._cached_model_sha256 is None:
            self._cached_model_sha256 = _sha256_file(self._model_path)
        if self._cached_piper_version is None:
            self._cached_piper_version = self._detect_piper_version()
        return {
            "model_sha256": self._cached_model_sha256,
            "piper_version": self._cached_piper_version,
        }

    def _detect_piper_version(self) -> str:
        try:
            res = subprocess.run(
                [self._piper_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                shell=False,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return "unknown"
        lines = (res.stdout or res.stderr).strip().splitlines()
        return lines[0].strip()[:32] if res.returncode == 0 and lines else "unknown"

    def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        """Synthesize `text` via Piper stdin (shell=False) and resample to 48 kHz mono PCM WAV."""
        cleaned = text.strip()
        if not cleaned:
            msg = "Cannot synthesize empty narration text with PiperTTSAdapter."
            raise ValidationGateError(msg)
        meta = self.validate_setup()
        model_sha256 = meta["model_sha256"]
        piper_version = meta["piper_version"]

        output_path.parent.mkdir(parents=True, exist_ok=True)
        suffix = uuid.uuid4().hex[:10]
        raw_wav = output_path.with_name(f".{output_path.name}.{suffix}.raw.wav")
        norm_wav = output_path.with_name(f".{output_path.name}.{suffix}.48k.wav")

        piper_cmd = [
            self._piper_bin,
            "--model",
            str(self._model_path),
            "--length-scale",
            f"{self._length_scale:.2f}",
            "--output_file",
            str(raw_wav),
        ]
        if self._config_path is not None:
            piper_cmd.extend(["--config", str(self._config_path)])

        try:
            proc = subprocess.run(
                piper_cmd,
                input=cleaned,
                capture_output=True,
                text=True,
                timeout=self._timeout_sec,
                shell=False,
                check=False,
            )
            if proc.returncode != 0 or not raw_wav.is_file():
                msg = f"Piper TTS failed (exit={proc.returncode}): {proc.stderr[-600:]}"
                raise ValidationGateError(msg)

            resample_cmd = [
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
                resample_cmd,
                capture_output=True,
                text=True,
                timeout=self._timeout_sec,
                shell=False,
                check=False,
            )
            if res.returncode != 0 or not norm_wav.is_file():
                msg = f"FFmpeg 48kHz resample failed (exit={res.returncode}): {res.stderr[-600:]}"
                raise ValidationGateError(msg)

            norm_wav.replace(output_path)
        finally:
            raw_wav.unlink(missing_ok=True)
            norm_wav.unlink(missing_ok=True)

        duration_sec, sample_rate_hz = _read_wav_info(output_path)
        sha256_hash = _sha256_file(output_path)
        config_sha256 = (
            _sha256_file(self._config_path) if self._config_path is not None else None
        )
        params_hash = _canonical_params_hash(
            {
                "adapter": "piper_tts_v2",
                "piper_version": piper_version,
                "model_name": self._model_path.name,
                "model_sha256": model_sha256,
                "config_sha256": config_sha256,
                "voice_id": voice_id,
                "length_scale": self._length_scale,
                "text_sha256": hashlib.sha256(cleaned.encode()).hexdigest(),
            }
        )
        model_version = f"piper:{piper_version}+{model_sha256[:12]}"[:64]
        logger.info(
            "piper_tts_synthesized",
            voice_id=voice_id,
            model_name=self._model_path.name,
            model_sha256=model_sha256[:12],
            duration_sec=round(duration_sec, 3),
        )
        return SpeechSynthesisResult(
            audio_path=output_path,
            duration_sec=duration_sec,
            sample_rate_hz=sample_rate_hz,
            sha256_hash=sha256_hash,
            source_provider="local_piper_tts",
            model_id=self._model_path.stem[:128],
            model_version=model_version,
            params_hash=params_hash,
            voice_profile_id=voice_id.strip() or self._model_path.stem,
            generation_params={
                "tts_provider": "piper",
                "length_scale": self._length_scale,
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
                "with PiperTTSAdapter."
            )
            raise ValidationGateError(
                msg,
                context={"requested_provider": provider_norm, "active_provider": "piper"},
            )
        return self.synthesize(
            text=text,
            voice_id=voice_config.voice_profile_id,
            output_path=output_path,
        )
