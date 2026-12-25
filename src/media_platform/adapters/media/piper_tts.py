"""Local Piper ONNX CLI adapter obeying TTSProviderPort (zero-shell, 48 kHz normalized WAV)."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any

from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.ports.media import SpeechSynthesisResult

logger = get_logger(__name__)

_TARGET_SAMPLE_RATE_HZ = 48_000
_CHUNK_SIZE = 1024 * 1024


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

    def _validate_runtime_assets(self) -> None:
        if not self._model_path.is_file():
            msg = f"Piper ONNX model file not found: {self._model_path}"
            raise ValidationGateError(msg)
        if self._config_path is not None and not self._config_path.is_file():
            msg = f"Piper model config file not found: {self._config_path}"
            raise ValidationGateError(msg)
        if shutil.which(self._piper_bin) is None:
            msg = (
                f"Piper executable '{self._piper_bin}' not found on PATH. "
                "Install piper-tts or pass an explicit piper_bin path."
            )
            raise ValidationGateError(msg)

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
        self._validate_runtime_assets()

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
        params_hash = _canonical_params_hash(
            {
                "adapter": "piper_tts_v1",
                "model_name": self._model_path.name,
                "voice_id": voice_id,
                "length_scale": self._length_scale,
                "text_sha256": hashlib.sha256(cleaned.encode("utf-8")).hexdigest(),
            }
        )
        logger.info(
            "piper_tts_synthesized",
            voice_id=voice_id,
            model_name=self._model_path.name,
            duration_sec=round(duration_sec, 3),
        )
        return SpeechSynthesisResult(
            audio_path=output_path,
            duration_sec=duration_sec,
            sample_rate_hz=sample_rate_hz,
            sha256_hash=sha256_hash,
            source_provider="local_piper_tts",
            model_id=self._model_path.stem[:128],
            model_version="1.0",
            params_hash=params_hash,
        )
