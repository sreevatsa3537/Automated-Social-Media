"""Media production ports (TTS, forced word alignment, visuals, and background music)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator


def canonical_params_hash(params: dict[str, Any]) -> str:
    """Compute a deterministic 64-char SHA-256 hex digest for asset-generation parameters."""
    raw = json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


class WordTimestamp(BaseModel):
    """Single word-level alignment entry produced by forced alignment (e.g., faster-whisper)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    word: str = Field(min_length=1, max_length=128)
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> WordTimestamp:
        if self.end_sec <= self.start_sec:
            msg = f"WordTimestamp end_sec ({self.end_sec}) must be > start_sec ({self.start_sec})."
            raise ValueError(msg)
        return self


class TTSRequest(BaseModel):
    """Input request for synthesizing a single narration segment to normalized WAV audio."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    text: str = Field(min_length=1, max_length=1200)
    voice_id: str = Field(min_length=1, max_length=64)
    sample_rate_hz: int = Field(default=48000, ge=16000, le=96000)
    min_duration_sec: float = Field(default=1.0, gt=0.0, le=60.0)


class SceneAudioAsset(BaseModel):
    """Synthesized mono WAV stem for one scene along with deterministic provenance metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    audio_path: Path
    duration_sec: float = Field(gt=0.0)
    sample_rate_hz: int = Field(ge=16000, le=96000)
    sha256_hash: str = Field(min_length=64, max_length=64)
    source_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="1.0", min_length=1, max_length=64)
    params_hash: str = Field(min_length=64, max_length=64)


class AlignmentResult(BaseModel):
    """Word-level forced-alignment output aligned to a narration audio stem."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    words: tuple[WordTimestamp, ...] = Field(min_length=1)
    source_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="1.0", min_length=1, max_length=64)
    params_hash: str = Field(min_length=64, max_length=64)


class VisualRequest(BaseModel):
    """Input request for generating one vertical 9:16 visual image/frame for a scene."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    prompt: str = Field(min_length=1, max_length=1200)
    width: int = Field(default=1080, ge=360, le=3840)
    height: int = Field(default=1920, ge=640, le=3840)
    seed: int = Field(default=0, ge=0)


class SceneVisualAsset(BaseModel):
    """Generated vertical scene image asset with deterministic provenance metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    image_path: Path
    width: int = Field(ge=360, le=3840)
    height: int = Field(ge=640, le=3840)
    sha256_hash: str = Field(min_length=64, max_length=64)
    source_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="1.0", min_length=1, max_length=64)
    params_hash: str = Field(min_length=64, max_length=64)


class BGMRequest(BaseModel):
    """Input request for provisioning or synthesizing a background music bed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mood: str = Field(min_length=1, max_length=64)
    duration_sec: float = Field(gt=0.0, le=300.0)
    sample_rate_hz: int = Field(default=48000, ge=16000, le=96000)


class BGMAsset(BaseModel):
    """Background music audio stem with deterministic provenance metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    audio_path: Path
    duration_sec: float = Field(gt=0.0)
    sample_rate_hz: int = Field(ge=16000, le=96000)
    sha256_hash: str = Field(min_length=64, max_length=64)
    source_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="1.0", min_length=1, max_length=64)
    params_hash: str = Field(min_length=64, max_length=64)


class TTSProviderPort(Protocol):
    """Port interface for local or remote text-to-speech engines (e.g., Kokoro-82M / Piper)."""

    def synthesize(self, request: TTSRequest, output_path: Path) -> SceneAudioAsset:
        """Synthesize narration text into a mono WAV file at `output_path`."""
        ...


class ForcedAlignmentPort(Protocol):
    """Port interface for word-level timestamp alignment (e.g., faster-whisper)."""

    def align(
        self,
        *,
        audio_path: Path,
        transcript: str,
        duration_sec: float,
    ) -> AlignmentResult:
        """Return monotonic word-level timestamps covering `transcript` within `duration_sec`."""
        ...


class VisualGeneratorPort(Protocol):
    """Port interface for generating 9:16 vertical scene visuals."""

    def generate_scene_image(self, request: VisualRequest, output_path: Path) -> SceneVisualAsset:
        """Generate a vertical PNG/JPEG image at `output_path` matching `request` dimensions."""
        ...


class BGMProviderPort(Protocol):
    """Port interface for selecting or synthesizing mood-matched background music stems."""

    def provide_bgm(self, request: BGMRequest, output_path: Path) -> BGMAsset:
        """Write a WAV background music bed of at least `request.duration_sec` to `output_path`."""
        ...
