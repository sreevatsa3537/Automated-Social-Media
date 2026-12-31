"""Media production ports (TTS, alignment, visuals, BGM, references, semantic & ShotPlan QA)."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from media_platform.contracts.production_package import (
    NarratorVoiceConfig,
    SceneContinuityMetadata,
    VisualContinuitySpec,
)
from media_platform.contracts.shot_plan import ShotPlan
from media_platform.contracts.visual_qa import ShotVisualQAResult
from media_platform.ports.storage import validate_sha256_hex

VisualMediaType = Literal["image", "video"]
VisualSemanticStatus = Literal["VERIFIED_PASS", "VERIFIED_FAIL", "UNVERIFIED"]
VisualReferenceSourceKind = Literal["current_episode_scene", "cross_episode_artifact"]

_CONTINUITY_CONTEXT_PREFIX = "__CONTINUITY_V2__:"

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
    "zoom_out": "slow unsettling pull-back camera movement revealing surroundings",
    "pan_left": "slow controlled horizontal pan left across physical textures",
    "pan_right": "slow controlled horizontal pan right revealing details in shadow",
}
_DEFAULT_NEGATIVE_PROMPT = (
    "abstract geometric rectangles, solid color gradient, color bars, flat placeholder, "
    "text overlay, subtitles, watermark, logo, cartoon, low quality, static freeze frame"
)
_NIGHT_NEGATIVE_ADDITIONS = (
    "daylight, sunlight, sunny, daytime, morning light, midday sun, blue sky, bright outdoor sky"
)
_INTERIOR_NEGATIVE_ADDITIONS = (
    "exterior, outside of house, house exterior, building facade, outdoor street, "
    "front yard, driveway, trees, open sky, clouds"
)
_DAY_NEGATIVE_ADDITIONS = "pitch black midnight darkness, heavy night shadows"


class SceneVisualPromptSpec(BaseModel):
    """Scene-specific semantic visual brief derived from visual bible, scene, and narration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    narration_text: str = Field(default="", max_length=1200)
    scene_description: str = Field(min_length=1, max_length=4000)
    cinematic_prompt: str = Field(min_length=1, max_length=4800)
    negative_prompt: str = Field(default=_DEFAULT_NEGATIVE_PROMPT, max_length=1200)
    search_queries: tuple[str, ...] = Field(min_length=1, max_length=5)
    expected_keywords: tuple[str, ...] = Field(min_length=1, max_length=24)
    camera_motion: str = Field(default="static", max_length=32)
    target_duration_sec: float = Field(default=4.0, gt=0.0, le=60.0)
    aspect_ratio: str = Field(default="9:16", min_length=3, max_length=16)
    location_id: str = Field(default="", max_length=96)
    environment_type: str = Field(default="", max_length=32)
    time_of_day: str = Field(default="", max_length=32)
    series_visual_seed: int | None = Field(default=None, ge=0)
    estimated_word_count: int = Field(default=0, ge=0)


def encode_scene_continuity_context(
    *,
    visual_continuity: VisualContinuitySpec | None,
    scene_continuity: SceneContinuityMetadata | None,
) -> str:
    """Serialize structured continuity metadata into `scene_context` for port compatibility."""
    if visual_continuity is None and scene_continuity is None:
        return ""
    payload = {
        "visual_continuity": (
            visual_continuity.model_dump(mode="json") if visual_continuity is not None else None
        ),
        "scene_continuity": (
            scene_continuity.model_dump(mode="json") if scene_continuity is not None else None
        ),
    }
    return _CONTINUITY_CONTEXT_PREFIX + json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )


def decode_scene_continuity_context(
    scene_context: str,
) -> tuple[VisualContinuitySpec | None, SceneContinuityMetadata | None, str]:
    """Extract structured continuity metadata if encoded in `scene_context`, else plain text."""
    stripped = scene_context.strip()
    if not stripped.startswith(_CONTINUITY_CONTEXT_PREFIX):
        return None, None, stripped
    raw_json = stripped[len(_CONTINUITY_CONTEXT_PREFIX) :]
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return None, None, ""
    if not isinstance(parsed, dict):
        return None, None, ""
    vc_raw = parsed.get("visual_continuity")
    sc_raw = parsed.get("scene_continuity")
    vc = VisualContinuitySpec.model_validate(vc_raw) if isinstance(vc_raw, dict) else None
    sc = SceneContinuityMetadata.model_validate(sc_raw) if isinstance(sc_raw, dict) else None
    return vc, sc, ""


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


def _dedup_comma_terms(parts: list[str]) -> str:
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        for item in part.split(","):
            cleaned = item.strip()
            key = cleaned.lower()
            if cleaned and key not in seen:
                seen.add(key)
                out.append(cleaned)
    return ", ".join(out)


def build_scene_visual_prompt(
    *,
    scene_index: int,
    visual_prompt: str,
    narration_text: str = "",
    camera_motion: str = "static",
    target_duration_sec: float = 4.0,
    scene_context: str = "",
    visual_continuity: VisualContinuitySpec | None = None,
    scene_continuity: SceneContinuityMetadata | None = None,
) -> SceneVisualPromptSpec:
    """Derive continuity-locked visual prompt, environment negative prompt, and search queries."""
    clean_desc = visual_prompt.strip()
    clean_narr = narration_text.strip()
    if not clean_desc:
        msg = "visual_prompt must be non-empty."
        raise ValueError(msg)

    ctx_vc, ctx_sc, plain_ctx = decode_scene_continuity_context(scene_context)
    eff_vc = visual_continuity or ctx_vc
    eff_sc = scene_continuity or ctx_sc

    eff_loc_id = ""
    eff_loc_desc = ""
    eff_env = ""
    eff_time = ""
    eff_lighting = ""
    eff_grade = ""
    eff_style = ""
    series_seed: int | None = None

    if eff_vc is not None:
        eff_loc_id = eff_vc.primary_location_id
        eff_loc_desc = eff_vc.primary_location_description
        eff_env = eff_vc.environment_type
        eff_time = eff_vc.time_of_day
        light_bits = [
            b
            for b in (
                eff_vc.lighting_palette,
                eff_vc.lighting_source,
                eff_vc.lighting_direction,
                eff_vc.lighting_intensity_and_temp,
            )
            if b.strip()
        ]
        eff_lighting = ", ".join(light_bits)
        eff_grade = eff_vc.color_grade
        eff_style = eff_vc.cinematic_style_anchor
        series_seed = eff_vc.series_visual_seed

    if eff_sc is not None:
        eff_loc_id = eff_sc.location_id or eff_loc_id
        eff_loc_desc = eff_sc.location_description or eff_loc_desc
        eff_env = eff_sc.environment_type
        eff_time = eff_sc.time_of_day
        if eff_sc.lighting_override.strip():
            eff_lighting = eff_sc.lighting_override.strip()

    combined = f"{clean_desc} {clean_narr}".strip()
    motion_desc = _CAMERA_MOTION_DESCRIPTIONS.get(
        camera_motion, _CAMERA_MOTION_DESCRIPTIONS["static"]
    )

    framing_cues: list[str] = []
    if _MACRO_CUES_RE.search(combined):
        framing_cues.append(
            "extreme macro cinematography, crisp physical surface detail, shallow depth of field"
        )
    if _TIME_WORDS_RE.search(combined):
        framing_cues.append("low-key nocturnal shadows")
    if not framing_cues:
        framing_cues.append("photorealistic vertical live-action film still, natural grain")

    prompt_parts: list[str] = []
    if eff_vc is not None or eff_sc is not None:
        setting_prefix = [
            p
            for p in (
                f"{eff_time}time" if eff_time == "night" else eff_time,
                eff_env,
                eff_loc_desc or eff_loc_id,
            )
            if p
        ]
        if setting_prefix:
            prompt_parts.append(f"{', '.join(setting_prefix)}.")
        prompt_parts.append(f"{clean_desc}.")
        if eff_lighting:
            prompt_parts.append(f"Lighting: {eff_lighting}.")
        if eff_grade or eff_style:
            style_line = ", ".join(p for p in (eff_grade, eff_style) if p)
            prompt_parts.append(f"Look: {style_line}.")
        if eff_sc is not None and eff_sc.characters_present and eff_vc is not None:
            char_descs = [
                f"{name}: {eff_vc.character_visual_signatures[name]}"
                for name in eff_sc.characters_present
                if name in eff_vc.character_visual_signatures
            ]
            if char_descs:
                prompt_parts.append(f"Subjects: {'; '.join(char_descs)}.")
        if eff_sc is not None and eff_sc.prop_states:
            prop_bits = [f"{p.description} ({p.state})" for p in eff_sc.prop_states[:3]]
            prompt_parts.append(f"Props: {'; '.join(prop_bits)}.")
        if eff_vc is not None and eff_vc.recurring_environment_details:
            prompt_parts.append(
                f"Details: {', '.join(eff_vc.recurring_environment_details[:3])}."
            )
        prompt_parts.append(f"Cinematography: {'; '.join(framing_cues)}. {motion_desc}.")
    else:
        prompt_parts.append(f"Vertical 9:16 photorealistic cinematic video footage: {clean_desc}.")
        if clean_narr:
            prompt_parts.append(f"Visualizing the narrative moment: {clean_narr}")
        if plain_ctx:
            prompt_parts.append(f"Scene context: {plain_ctx}.")
        prompt_parts.append(f"Cinematography: {'; '.join(framing_cues)}.")
        prompt_parts.append(f"Camera movement: {motion_desc}.")
        prompt_parts.append("No on-screen text or watermarks.")

    cinematic_prompt = " ".join(prompt_parts)[:4800]

    neg_parts: list[str] = [_DEFAULT_NEGATIVE_PROMPT]
    if eff_time == "night":
        neg_parts.append(_NIGHT_NEGATIVE_ADDITIONS)
    elif eff_time == "day":
        neg_parts.append(_DAY_NEGATIVE_ADDITIONS)
    if eff_env == "interior":
        neg_parts.append(_INTERIOR_NEGATIVE_ADDITIONS)
    if eff_vc is not None and eff_vc.forbidden_visual_elements:
        neg_parts.append(", ".join(eff_vc.forbidden_visual_elements))
    negative_prompt = _dedup_comma_terms(neg_parts)[:1200]

    desc_tokens = _extract_content_tokens(clean_desc)
    narr_tokens = _extract_content_tokens(clean_narr)
    loc_tokens = _extract_content_tokens(f"{eff_loc_id} {eff_loc_desc}")
    merged_tokens: list[str] = []
    for tok in [*desc_tokens, *narr_tokens, *loc_tokens]:
        if tok not in merged_tokens:
            merged_tokens.append(tok)

    if not merged_tokens:
        merged_tokens = ["cinematic", "scene"]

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
        scene_description=clean_desc[:4000],
        cinematic_prompt=cinematic_prompt,
        negative_prompt=negative_prompt,
        search_queries=tuple(queries[:5]),
        expected_keywords=tuple(merged_tokens[:20]),
        camera_motion=camera_motion,
        target_duration_sec=max(0.5, float(target_duration_sec)),
        aspect_ratio="9:16",
        location_id=eff_loc_id[:96],
        environment_type=eff_env[:32],
        time_of_day=eff_time[:32],
        series_visual_seed=series_seed,
        estimated_word_count=len(cinematic_prompt.split()),
    )


class WordTiming(BaseModel):
    """Exact start/end timestamp (seconds) for a single aligned spoken word."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    word: str = Field(min_length=1, max_length=120)
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)

    @model_validator(mode="after")
    def _validate_interval(self) -> WordTiming:
        if self.end_sec <= self.start_sec:
            msg = f"WordTiming end_sec ({self.end_sec}) must exceed start_sec ({self.start_sec})."
            raise ValueError(msg)
        return self


class SpeechSynthesisResult(BaseModel):
    """Verified 48 kHz mono 16-bit PCM WAV output from a TTSProviderPort."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    audio_path: Path
    duration_sec: float = Field(gt=0.0)
    sample_rate_hz: int = Field(default=48_000, ge=8000, le=96000)
    sha256_hash: str = Field(min_length=64, max_length=64)
    source_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="1.0", min_length=1, max_length=64)
    params_hash: str = Field(min_length=64, max_length=64)
    voice_profile_id: str | None = Field(default=None, max_length=128)
    generation_params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_hashes(self) -> SpeechSynthesisResult:
        validate_sha256_hex(self.sha256_hash)
        validate_sha256_hex(self.params_hash)
        return self


class AlignmentResult(BaseModel):
    """Word-level forced alignment result anchored to an audio WAV."""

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
    prompt_used: str = Field(default="", max_length=4800)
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


class VisualReferenceCandidate(BaseModel):
    """Typed, integrity-bound visual reference candidate for deterministic compatibility checks."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reference_id: str = Field(min_length=1, max_length=128)
    source_kind: VisualReferenceSourceKind
    image_path: Path
    sha256_hash: str = Field(min_length=64, max_length=64)
    scene_index: int | None = Field(default=None, ge=0)
    episode_number: int | None = Field(default=None, ge=1)
    series_slug: str = Field(default="", max_length=128)
    location_id: str = Field(default="", max_length=96)
    environment_type: str = Field(default="", max_length=32)
    time_of_day: str = Field(default="", max_length=32)
    lighting_summary: str = Field(default="", max_length=300)
    characters_present: tuple[str, ...] = Field(default_factory=tuple, max_length=16)
    wardrobe_anchors: dict[str, str] = Field(default_factory=dict)
    prop_states: dict[str, str] = Field(default_factory=dict)
    shot_plan_sha256: str = Field(default="", max_length=64)
    recency_rank: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _validate_sha(self) -> VisualReferenceCandidate:
        validate_sha256_hex(self.sha256_hash)
        if self.shot_plan_sha256:
            validate_sha256_hex(self.shot_plan_sha256)
        return self


class BGMAudioResult(BaseModel):
    """Verified 48 kHz background music bed WAV produced by a BGMProviderPort."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    audio_path: Path
    duration_sec: float = Field(gt=0.0)
    sample_rate_hz: int = Field(default=48_000, ge=8000, le=96000)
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


class SceneSemanticAudit(BaseModel):
    """Pixel-level semantic audit result for one generated scene image/video."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    status: VisualSemanticStatus
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    location_match: bool | None = None
    environment_match: bool | None = None
    time_of_day_match: bool | None = None
    lighting_match: bool | None = None
    explanation: str = Field(min_length=3, max_length=600)


class VisualSemanticAuditReport(BaseModel):
    """Aggregate visual-semantic pixel audit distinguishing true vision review from UNVERIFIED."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: VisualSemanticStatus
    reviewer_backend: str = Field(min_length=1, max_length=128)
    human_review_required: bool = True
    scene_audits: tuple[SceneSemanticAudit, ...] = Field(default_factory=tuple)
    summary: str = Field(default="", max_length=600)


class TTSProviderPort(Protocol):
    """Synthesize narration text to a verified 48 kHz mono 16-bit PCM WAV file."""

    def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        """Synthesize `text` using `voice_id` into `output_path`."""
        ...


@runtime_checkable
class ConfigurableTTSProviderPort(TTSProviderPort, Protocol):
    """Extended TTS port receiving full persisted `NarratorVoiceConfig` per scene/film."""

    def synthesize_with_config(
        self,
        *,
        text: str,
        voice_config: NarratorVoiceConfig,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        """Synthesize `text` honoring provider, model, profile, seed, and instructions."""
        ...


class ForcedAlignmentPort(Protocol):
    """Produce word-level timestamps aligned to a synthesized voiceover WAV."""

    def align(
        self,
        *,
        audio_path: Path,
        transcript_text: str,
        output_json_path: Path,
    ) -> AlignmentResult:
        """Align `transcript_text` to `audio_path` and persist canonical JSON."""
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


class VisualReferenceResolverPort(Protocol):
    """Tenant-scoped resolver retrieving verified persisted reference images across episodes."""

    def resolve_reference_artifacts(
        self,
        *,
        workspace_id: uuid.UUID,
        reference_asset_ids: Sequence[str],
        destination_dir: Path,
        series_slug: str | None = None,
        max_episode_number: int | None = None,
    ) -> tuple[VisualReferenceCandidate, ...]:
        """Resolve and hash-verify persisted reference artifacts strictly within `workspace_id`."""
        ...


class VisualSemanticReviewerPort(Protocol):
    """Inspect rendered image/video pixels against scene continuity expectations."""

    def review_scene_visual(
        self,
        *,
        visual: SceneVisualResult,
        spec: SceneVisualPromptSpec,
    ) -> SceneSemanticAudit:
        """Evaluate actual visual content against expected scene/location/time/lighting."""
        ...


class ShotPlanVisualQAReviewerPort(Protocol):
    """Inspect actual visual pixels/frames against an immutable approved ShotPlan."""

    def review_shot_visual(
        self,
        *,
        visual: SceneVisualResult,
        shot_plan: ShotPlan,
        narration_text: str,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        continuity_summary: str = "",
        cancellation_check: Any | None = None,
    ) -> ShotVisualQAResult:
        """Inspect actual raster image or extracted video frames against `shot_plan`."""
        ...


class BGMProviderPort(Protocol):
    """Generate or retrieve a background music WAV bed for a target mood and duration."""

    def generate_bgm(
        self,
        *,
        mood: str,
        duration_sec: float,
        output_path: Path,
    ) -> BGMAudioResult:
        """Produce a 48 kHz WAV BGM bed of at least `duration_sec` seconds."""
        ...
