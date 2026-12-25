"""Media production ports (TTS, forced alignment, visuals, BGM) decoupling pipeline from engines."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from media_platform.ports.storage import validate_sha256_hex


class WordTiming(BaseModel):
    """Exact start/end timestamp (seconds) for a single aligned spoken word."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    word: str = Field(min_length=1, max_length=128)
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)

    @model_validator(mode="after")
    def _validate_interval(self) -> WordTiming:
        if self.end_sec <= self.start_sec:
            msg = f"WordTiming end_sec ({self.end_sec}) must be > start_sec ({self.start_sec})."
            raise ValueError(msg)
        return self


class SpeechSynthesisResult(BaseModel):
    """Verified local WAV audio artifact produced by a TTSProviderPort adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    audio_path: Path
    duration_sec: float = Field(gt=0.0)
    sample_rate_hz: int = Field(ge=8000, le=96000)
    sha256_hash: str = Field(min_length=64, max_length=64)
    source_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="1.0", min_length=1, max_length=64)
    params_hash: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def _validate_hashes(self) -> SpeechSynthesisResult:
        validate_sha256_hex(self.sha256_hash)
        validate_sha256_hex(self.params_hash)
        return self


class AlignmentResult(BaseModel):
    """Word-level forced alignment result and serialized JSON artifact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    words: tuple[WordTiming, ...] = Field(min_length=1)
    transcript_path: Path
    sha256_hash: str = Field(min_length=64, max_length=64)
    source_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="1.0", min_length=1, max_length=64)
    params_hash: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def _validate_hashes(self) -> AlignmentResult:
        validate_sha256_hex(self.sha256_hash)
        validate_sha256_hex(self.params_hash)
        return self


class SceneVisualResult(BaseModel):
    """Verified raster visual asset produced for a single scene beat."""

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

    @model_validator(mode="after")
    def _validate_hashes(self) -> SceneVisualResult:
        validate_sha256_hex(self.sha256_hash)
        validate_sha256_hex(self.params_hash)
        return self


class BGMAudioResult(BaseModel):
    """Verified background music WAV stem ready for sidechain-ducked mixing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    audio_path: Path
    duration_sec: float = Field(gt=0.0)
    sample_rate_hz: int = Field(ge=8000, le=96000)
    sha256_hash: str = Field(min_length=64, max_length=64)
    source_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="1.0", min_length=1, max_length=64)
    params_hash: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def _validate_hashes(self) -> BGMAudioResult:
        validate_sha256_hex(self.sha256_hash)
        validate_sha256_hex(self.params_hash)
        return self


class TTSProviderPort(Protocol):
    """Synthesize narration text into a 48 kHz mono PCM WAV file."""

    def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        """Synthesize `text` using `voice_id` into `output_path`."""
        ...


class ForcedAlignmentPort(Protocol):
    """Align spoken narration audio to exact word-level timestamps."""

    def align(
        self,
        *,
        audio_path: Path,
        transcript_text: str,
        output_json_path: Path,
    ) -> AlignmentResult:
        """Produce word-level timestamps for `audio_path` and persist JSON to `output_json_path`."""
        ...


class VisualGeneratorPort(Protocol):
    """Generate a deterministic vertical scene visual image (e.g., 1080x1920 PNG)."""

    def generate_scene_visual(
        self,
        *,
        scene_index: int,
        visual_prompt: str,
        width: int,
        height: int,
        output_path: Path,
    ) -> SceneVisualResult:
        """Create a raster visual matching `visual_prompt` at `width x height`."""
        ...


class BGMProviderPort(Protocol):
    """Provide a mood-matched background music WAV stem for a target duration."""

    def generate_bgm(
        self,
        *,
        mood: str,
        duration_sec: float,
        output_path: Path,
    ) -> BGMAudioResult:
        """Generate or retrieve a BGM stem lasting at least `duration_sec`."""
        ...
