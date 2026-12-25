"""Media production ports (TTS, forced alignment, visuals, BGM) and scene prompt builder."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from media_platform.ports.storage import validate_sha256_hex

VisualMediaType = Literal["image", "video"]

_TOKEN_RE = re.compile(r"[a-zA-Z0-9]+")
_TIME_WORDS_RE = re.compile(
    r"\b(?:am|pm|midnight|o'clock|clock|two\s+fourteen|three\s+am|2:14|3:00)\b",
    re.IGNORECASE,
)
_MACRO_CUES_RE = re.compile(
    r"\b(?:macro|filings|dust|glittered|shavings|keyhole|deadbolt|latch|handle|close[- ]?up)\b",
    re.IGNORECASE,
)
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "beside",
        "beneath",
        "but",
        "by",
        "even",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "his",
        "in",
        "inside",
        "into",
        "is",
        "it",
        "its",
        "just",
        "left",
        "my",
        "nobody",
        "of",
        "on",
        "once",
        "one",
        "or",
        "other",
        "out",
        "over",
        "own",
        "she",
        "side",
        "slowly",
        "some",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "though",
        "to",
        "was",
        "were",
        "with",
        "without",
        "you",
        "your",
    }
)
_CAMERA_MOTION_DESCRIPTIONS: dict[str, str] = {
    "static": "locked-off tripod framing with subtle natural micro-movement",
    "zoom_in": "slow creeping push-in camera movement toward the central subject",
    "zoom_out": "slow unsettling pull-back camera movement revealing dark surroundings",
    "pan_left": "slow controlled horizontal pan left across physical textures",
    "pan_right": "slow controlled horizontal pan right revealing details in shadow",
}
_DEFAULT_NEGATIVE_PROMPT = (
    "abstract geometric rectangles, solid color gradient, color bars, flat placeholder, "
    "text overlay, subtitles, watermark, logo, cartoon, low quality, static freeze frame"
)


class SceneVisualPromptSpec(BaseModel):
    """Scene-specific semantic visual brief derived from narration and scene context."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    narration_text: str = Field(default="", max_length=1200)
    scene_description: str = Field(min_length=1, max_length=1200)
    cinematic_prompt: str = Field(min_length=1, max_length=2400)
    negative_prompt: str = Field(default=_DEFAULT_NEGATIVE_PROMPT, max_length=600)
    search_queries: tuple[str, ...] = Field(min_length=1, max_length=5)
    expected_keywords: tuple[str, ...] = Field(min_length=1, max_length=24)
    camera_motion: str = Field(default="static", max_length=32)
    target_duration_sec: float = Field(default=4.0, gt=0.0, le=60.0)
    aspect_ratio: str = Field(default="9:16", min_length=3, max_length=16)


def _extract_content_tokens(text: str) -> list[str]:
    seen: set[str] = set()
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text.lower()):
        if len(raw) < 3 or raw in _STOPWORDS or raw.isdigit():
            continue
        if raw not in seen:
            seen.add(raw)
            tokens.append(raw)
    return tokens


def build_scene_visual_prompt(
    *,
    scene_index: int,
    visual_prompt: str,
    narration_text: str = "",
    camera_motion: str = "static",
    target_duration_sec: float = 4.0,
    scene_context: str = "",
) -> SceneVisualPromptSpec:
    """Derive concrete cinematic prompt, stock queries, and relevance keywords from narration."""
    clean_desc = visual_prompt.strip()
    clean_narr = narration_text.strip()
    clean_ctx = scene_context.strip()
    if not clean_desc:
        msg = "visual_prompt must be non-empty."
        raise ValueError(msg)

    combined = f"{clean_desc} {clean_narr}".strip()
    motion_desc = _CAMERA_MOTION_DESCRIPTIONS.get(
        camera_motion, _CAMERA_MOTION_DESCRIPTIONS["static"]
    )

    framing_cues: list[str] = []
    if _MACRO_CUES_RE.search(combined):
        framing_cues.append(
            "extreme macro cinematography, crisp metallic/physical surface detail, shallow depth "
            "of field, directional practical beam lighting"
        )
    if _TIME_WORDS_RE.search(combined):
        framing_cues.append(
            "late-night low-key lighting, glowing digital clock or dark nocturnal interior shadows"
        )
    if not framing_cues:
        framing_cues.append(
            "photorealistic live-action vertical cinema, practical atmospheric lighting, "
            "natural film grain, shallow depth of field"
        )

    prompt_parts = [
        f"Vertical 9:16 photorealistic cinematic video footage: {clean_desc}.",
    ]
    if clean_narr:
        prompt_parts.append(f"Visualizing the narrative moment: {clean_narr}")
    if clean_ctx:
        prompt_parts.append(f"Story atmosphere: {clean_ctx}.")
    prompt_parts.append(f"Cinematography: {'; '.join(framing_cues)}.")
    prompt_parts.append(f"Camera movement: {motion_desc}.")
    prompt_parts.append("Continuous real-world physical motion, no on-screen text or watermarks.")
    cinematic_prompt = " ".join(prompt_parts)[:2400]

    desc_tokens = _extract_content_tokens(clean_desc)
    narr_tokens = _extract_content_tokens(clean_narr)
    merged_tokens: list[str] = []
    for tok in [*desc_tokens, *narr_tokens]:
        if tok not in merged_tokens:
            merged_tokens.append(tok)

    if not merged_tokens:
        merged_tokens = ["cinematic", "scene"]

    # Build targeted, non-generic stock video search queries prioritized by specificity.
    queries: list[str] = []
    if len(desc_tokens) >= 2:
        queries.append(" ".join(desc_tokens[:4]))
    if len(narr_tokens) >= 2:
        narr_q = " ".join(narr_tokens[:4])
        if narr_q not in queries:
            queries.append(narr_q)
    if _TIME_WORDS_RE.search(combined) and "night clock dark" not in queries:
        queries.append("night clock dark")
    if len(merged_tokens) >= 2:
        broad_q = " ".join(merged_tokens[:2])
        if broad_q not in queries:
            queries.append(broad_q)
    if not queries:
        queries.append(merged_tokens[0])

    return SceneVisualPromptSpec(
        scene_index=scene_index,
        narration_text=clean_narr[:1200],
        scene_description=clean_desc[:1200],
        cinematic_prompt=cinematic_prompt,
        negative_prompt=_DEFAULT_NEGATIVE_PROMPT,
        search_queries=tuple(queries[:5]),
        expected_keywords=tuple(merged_tokens[:20]),
        camera_motion=camera_motion,
        target_duration_sec=max(0.5, float(target_duration_sec)),
        aspect_ratio="9:16",
    )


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
    """Verified visual asset (video footage clip or raster frame) for a single scene beat."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    image_path: Path
    media_type: VisualMediaType = "image"
    width: int = Field(ge=360, le=3840)
    height: int = Field(ge=360, le=3840)
    duration_sec: float | None = Field(default=None, gt=0.0)
    fps: float | None = Field(default=None, gt=0.0)
    sha256_hash: str = Field(min_length=64, max_length=64)
    source_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="1.0", min_length=1, max_length=64)
    params_hash: str = Field(min_length=64, max_length=64)
    prompt_used: str = Field(default="", max_length=2400)
    provider_asset_id: str = Field(default="", max_length=256)
    is_placeholder: bool = Field(default=False)
    provider_metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def asset_path(self) -> Path:
        """Canonical path to the generated or retrieved scene visual file (MP4/MOV/PNG)."""
        return self.image_path

    @model_validator(mode="after")
    def _validate_hashes_and_media(self) -> SceneVisualResult:
        validate_sha256_hex(self.sha256_hash)
        validate_sha256_hex(self.params_hash)
        if self.media_type == "video" and (self.duration_sec is None or self.duration_sec <= 0.0):
            msg = "SceneVisualResult with media_type='video' requires positive duration_sec."
            raise ValueError(msg)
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
    """Generate or retrieve scene-specific visual footage (video clip or raster image)."""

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
        """Produce a verified visual asset matching the scene narration and visual description."""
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
