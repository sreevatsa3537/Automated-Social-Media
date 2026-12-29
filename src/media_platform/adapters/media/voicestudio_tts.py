"""Local VoiceStudio neural TTS adapter (`debpalash/VoiceStudio`) obeying TTSProviderPort.

Connects to VoiceStudio's local OpenAI-compatible HTTP endpoint
(`POST http://127.0.0.1:3900/v1/audio/speech`), which runs OmniVoice / CosyVoice GGUF models
natively via Vulkan on Intel Arc / AMD / NVIDIA or CPU at `$0.00`.
Normalizes output strictly to 48 kHz mono 16-bit PCM WAV via FFmpeg (`shell=False`).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.core.visual_config import DEFAULT_VOICESTUDIO_MODEL
from media_platform.ports.media import SpeechSynthesisResult

logger = get_logger(__name__)

_TARGET_SAMPLE_RATE = 48_000
_CHUNK_SIZE = 1024 * 1024
_MAX_AUDIO_BYTES = 50 * 1024 * 1024


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_params_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(raw).hexdigest()


def _inspect_wav(path: Path) -> tuple[float, int, int, int]:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
    if frames <= 0 or rate <= 0:
        msg = f"VoiceStudio produced an invalid or empty WAV file: {path}"
        raise ValidationGateError(msg)
    return frames / float(rate), rate, channels, sampwidth


class VoiceStudioTTSAdapter:
    """Local `$0.00` neural TTS adapter calling `debpalash/VoiceStudio` OpenAI-compatible API."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:3900",
        model: str = DEFAULT_VOICESTUDIO_MODEL,
        api_key: SecretStr | None = None,
        speed: float = 1.0,
        ffmpeg_bin: str = "ffmpeg",
        timeout_sec: float = 120.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        cleaned = base_url.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            msg = f"VOICESTUDIO_BASE_URL must be an http/https URL, got '{base_url}'."
            raise ValidationGateError(msg)
        self._base_url = cleaned
        self._model = model.strip() or DEFAULT_VOICESTUDIO_MODEL
        self._api_key = api_key
        self._speed = max(0.5, min(2.0, speed))
        self._ffmpeg_bin = ffmpeg_bin
        self._timeout_sec = timeout_sec
        self._transport = transport

    def _normalize_to_48khz_mono_wav(self, src_path: Path, dest_path: Path) -> None:
        cmd = [
            self._ffmpeg_bin,
            "-hide_banner",
            "-y",
            "-i",
            str(src_path.resolve()),
            "-ar",
            str(_TARGET_SAMPLE_RATE),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(dest_path.resolve()),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
                shell=False,
                check=False,
            )
        except FileNotFoundError as exc:
            msg = f"FFmpeg binary '{self._ffmpeg_bin}' not found for VoiceStudio WAV resample."
            raise ValidationGateError(msg) from exc
        if proc.returncode != 0 or not dest_path.is_file():
            msg = f"FFmpeg failed normalizing VoiceStudio audio: {proc.stderr[-400:]}"
            raise ValidationGateError(msg)

    def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        cleaned = text.strip()
        if not cleaned:
            msg = "Cannot synthesize empty narration text with VoiceStudioTTSAdapter."
            raise ValidationGateError(msg)

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key is not None and self._api_key.get_secret_value().strip():
            headers["Authorization"] = f"Bearer {self._api_key.get_secret_value().strip()}"

        url = f"{self._base_url}/v1/audio/speech"
        body = {
            "model": self._model,
            "input": cleaned,
            "voice": voice_id.strip() or "default",
            "response_format": "wav",
            "speed": self._speed,
        }

        output_path.parent.mkdir(parents=True, exist_ok=True)
        suffix = uuid.uuid4().hex[:10]
        raw_tmp = output_path.with_name(f".{output_path.name}.{suffix}.raw.wav")
        norm_tmp = output_path.with_name(f".{output_path.name}.{suffix}.norm.wav")

        try:
            with httpx.Client(timeout=self._timeout_sec, transport=self._transport) as client:
                try:
                    resp = client.post(url, headers=headers, json=body)
                except httpx.HTTPError as exc:
                    msg = (
                        f"VoiceStudio TTS server unreachable at {self._base_url}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    raise ValidationGateError(msg) from exc

            if resp.status_code in {401, 403}:
                msg = f"VoiceStudio authentication failed (HTTP {resp.status_code})."
                raise SecurityViolationError(msg)
            if resp.status_code >= 400:
                msg = f"VoiceStudio TTS failed (HTTP {resp.status_code}): {resp.text[:300]}"
                raise ValidationGateError(msg)
            if not resp.content or len(resp.content) > _MAX_AUDIO_BYTES:
                msg = f"VoiceStudio returned invalid audio payload size ({len(resp.content)} bytes)."
                raise ValidationGateError(msg)

            raw_tmp.write_bytes(resp.content)

            needs_resample = True
            try:
                _dur, rate, ch, sw = _inspect_wav(raw_tmp)
                if rate == _TARGET_SAMPLE_RATE and ch == 1 and sw == 2:
                    needs_resample = False
            except (wave.Error, ValidationGateError):
                needs_resample = True

            if needs_resample:
                self._normalize_to_48khz_mono_wav(raw_tmp, norm_tmp)
                norm_tmp.replace(output_path)
            else:
                raw_tmp.replace(output_path)
        finally:
            raw_tmp.unlink(missing_ok=True)
            norm_tmp.unlink(missing_ok=True)

        duration_sec, sample_rate_hz, _, _ = _inspect_wav(output_path)
        sha256_hash = _sha256_file(output_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "voicestudio_tts_v1",
                "model": self._model,
                "voice_id": voice_id,
                "speed": self._speed,
                "text_sha256": hashlib.sha256(cleaned.encode()).hexdigest(),
            }
        )
        logger.info(
            "voicestudio_tts_synthesized",
            model=self._model,
            voice_id=voice_id,
            duration_sec=round(duration_sec, 3),
        )
        return SpeechSynthesisResult(
            audio_path=output_path,
            duration_sec=duration_sec,
            sample_rate_hz=sample_rate_hz,
            sha256_hash=sha256_hash,
            source_provider="local_voicestudio_tts",
            model_id=f"voicestudio:{self._model}"[:128],
            model_version="1.0",
            params_hash=params_hash,
        )
