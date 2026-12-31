"""Multimodal Gemini free-tier Visual QA reviewer inspecting real pixels against ShotPlans.

Architectural & zero-investment invariants:
- Uses ONLY `StructuredLLMGeneratorPort` (`StructuredLLMService`) — zero direct HTTP clients,
  zero database/runtime/production imports.
- Enforces the configured free-tier `gemini_free` profile (`provider == 'gemini'`,
  `is_paid_tier == False`, `fallback_profiles == ()`) at initialization/runtime.
- Sends actual validated raster image bytes or deterministic FFmpeg-sampled video frames
  (20%, 50%, 80%, <= 3 frames, <= 1024px long edge JPEG) via `LLMMediaInput`.
- Conservatively adjudicates verdicts (`PASS`, `FAIL`, `NEEDS_HUMAN_REVIEW`, `UNVERIFIED`):
  quota exhaustion (HTTP 429) or reviewer unavailability returns `UNVERIFIED` with
  `human_review_required=True` rather than fabricating an image-quality `FAIL` or `PASS`.
- Never logs raw image bytes or API keys.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from media_platform.contracts.shot_plan import ShotPlan
from media_platform.contracts.visual_qa import (
    ShotVisualQAResult,
    VisualQACheckCategory,
    VisualQACheckResult,
    VisualQAStatus,
)
from media_platform.core.errors import (
    BudgetEnforcementError,
    QuotaExceededError,
    SecurityViolationError,
    TransientProviderError,
    ValidationGateError,
)
from media_platform.core.logging import get_logger
from media_platform.ports.llm import (
    MAX_LLM_IMAGE_BYTES,
    LLMImageMimeType,
    LLMMediaInput,
    ModelProfile,
    ModelProfileRegistry,
    StructuredLLMGeneratorPort,
)
from media_platform.ports.media import SceneVisualResult

logger = get_logger(__name__)

DEFAULT_VISUAL_QA_PROFILE = "gemini_free"
MAX_VIDEO_REVIEW_FRAMES = 3
MAX_FRAME_LONG_EDGE_PX = 1024
MAX_RASTER_INLINE_BYTES = 2 * 1024 * 1024  # 2 MiB conservative cap (<= MAX_LLM_IMAGE_BYTES)
_CHUNK_SIZE = 1024 * 1024
_ZERO_USD = Decimal("0.000000")

_VISUAL_QA_SYSTEM_PROMPT = (
    "You are a strict multimodal film Visual QA Inspector.\n"
    "Compare the ACTUAL supplied image or video frames against the narration and immutable "
    "approved ShotPlan.\n"
    "Rules:\n"
    "1. Inspect ONLY what is genuinely visible in the supplied pixels. NEVER mark a check PASS "
    "merely because the ShotPlan or prompt mentions that object or action.\n"
    "2. Explicitly distinguish visible evidence, missing evidence, contradictory evidence, and "
    "ambiguous evidence.\n"
    "3. Evaluate EVERY listed applicable check_id and report exact observed_visual_evidence.\n"
    "4. If the supplied media consists of sampled video frames, remember they are temporal "
    "samples, not the complete video. If the critical narrated action is not visible in the "
    "sampled frames, mark that check UNCERTAIN and overall_status='NEEDS_HUMAN_REVIEW', never PASS.\n"
    "5. A vision model cannot prove exact 3D geometry; if a spatial relationship (beside, "
    "beneath, behind, reaching_towards) is ambiguous or occluded, mark status='UNCERTAIN' and "
    "overall_status='NEEDS_HUMAN_REVIEW' instead of fabricating certainty.\n"
    "6. Confidence is an estimate in [0.0, 1.0], not a calibrated probability.\n"
    "7. When overall_status='FAIL', provide concrete, non-contradictory corrective_instructions "
    "referencing the approved ShotPlan so the image generator can fix only what is wrong.\n"
    "8. Return ONLY strict JSON matching the schema."
)


class _ModelVisualQAResponse(BaseModel):
    """Structured JSON verdict returned by Gemini multimodal inspection."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    overall_status: VisualQAStatus
    confidence: float = Field(ge=0.0, le=1.0)
    checks: tuple[VisualQACheckResult, ...] = Field(min_length=1, max_length=20)
    summary: str = Field(min_length=3, max_length=800)
    corrective_instructions: tuple[str, ...] = Field(default_factory=tuple, max_length=10)


def _check_cancelled(cancellation_check: Any | None, stage: str) -> None:
    if cancellation_check is None:
        return
    raise_fn = getattr(cancellation_check, "raise_if_cancelled", None)
    if callable(raise_fn):
        raise_fn(stage)
        return
    is_cancelled_fn = getattr(cancellation_check, "is_cancelled", None)
    if callable(is_cancelled_fn) and bool(is_cancelled_fn()):
        msg = f"Visual QA cancelled during stage '{stage}'."
        raise ValidationGateError(msg, context={"cancelled": True, "stage": stage})


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def detect_raster_mime_type(data: bytes) -> LLMImageMimeType:
    """Validate raster image magic bytes (never trusting arbitrary filename extensions)."""
    if len(data) < 12:
        msg = "Image file is too small or corrupted to be a valid PNG/JPEG/WebP."
        raise ValidationGateError(msg)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    msg = "Unsupported or corrupted image bytes; only valid PNG, JPEG, and WebP are permitted."
    raise ValidationGateError(msg)


def validate_free_visual_qa_profile(
    *,
    profile_name: str,
    registry: ModelProfileRegistry,
) -> ModelProfile:
    """Enforce zero-investment policy: Gemini free-tier only, zero paid/local fallbacks."""
    profile = registry.get(profile_name)
    if profile.provider.strip().lower() != "gemini":
        msg = (
            f"Visual QA profile '{profile_name}' uses provider '{profile.provider}'; "
            "only provider='gemini' is permitted."
        )
        raise SecurityViolationError(msg, context={"profile_name": profile_name})
    if profile.is_paid_tier:
        msg = (
            f"Visual QA profile '{profile_name}' is a paid tier; only non-paid free-tier "
            "profiles are permitted under the zero-investment constraint."
        )
        raise SecurityViolationError(msg, context={"profile_name": profile_name})
    if profile.fallback_profiles:
        msg = (
            f"Visual QA profile '{profile_name}' defines fallback_profiles="
            f"{list(profile.fallback_profiles)}; fallback profiles are forbidden for visual QA."
        )
        raise SecurityViolationError(msg, context={"profile_name": profile_name})
    return profile


def compute_video_sample_timestamps(duration_sec: float) -> tuple[float, ...]:
    """Compute deterministic deduplicated sample timestamps at 20%, 50%, 80% (max 3 frames)."""
    if duration_sec <= 0.0:
        return (0.0,)
    if duration_sec < 0.6:
        return (round(duration_sec * 0.5, 3),)
    raw = [round(duration_sec * frac, 3) for frac in (0.20, 0.50, 0.80)]
    deduped: list[float] = []
    for ts in raw:
        bounded = max(0.0, min(round(duration_sec - 0.05, 3), ts))
        if not deduped or abs(bounded - deduped[-1]) >= 0.05:
            deduped.append(bounded)
    return tuple(deduped[:MAX_VIDEO_REVIEW_FRAMES])


def _resize_raster_with_ffmpeg(
    *,
    src_path: Path,
    ffmpeg_bin: str,
    max_long_edge: int,
    cancellation_check: Any | None,
) -> LLMMediaInput:
    _check_cancelled(cancellation_check, "visual_qa_resize_image")
    tmp_dir = Path(tempfile.mkdtemp(prefix="vqa_img_"))
    try:
        out_jpg = tmp_dir / "resized.jpg"
        scale_filter = (
            f"scale='min({max_long_edge},iw)':'min({max_long_edge},ih)'"
            ":force_original_aspect_ratio=decrease"
        )
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(src_path.resolve()),
            "-vf",
            scale_filter,
            "-frames:v",
            "1",
            "-q:v",
            "4",
            str(out_jpg),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            shell=False,
            check=False,
        )
        if proc.returncode != 0 or not out_jpg.is_file():
            msg = f"FFmpeg failed resizing oversized image '{src_path.name}': {proc.stderr[-300:]}"
            raise ValidationGateError(msg)
        data = out_jpg.read_bytes()
        mime = detect_raster_mime_type(data)
        return LLMMediaInput.from_bytes(data, mime_type=mime)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def extract_video_review_frames(
    *,
    video_path: Path,
    duration_sec: float | None,
    ffmpeg_bin: str = "ffmpeg",
    max_long_edge: int = MAX_FRAME_LONG_EDGE_PX,
    cancellation_check: Any | None = None,
) -> tuple[LLMMediaInput, ...]:
    """Extract up to 3 deterministic JPEG frames (20%, 50%, 80%) with guaranteed temp cleanup."""
    if not video_path.is_file():
        msg = f"Video file not found for visual QA frame extraction: {video_path}"
        raise ValidationGateError(msg)

    _check_cancelled(cancellation_check, "visual_qa_extract_frames_start")
    timestamps = compute_video_sample_timestamps(float(duration_sec or 2.0))
    tmp_dir = Path(tempfile.mkdtemp(prefix="vqa_frames_"))
    frames: list[LLMMediaInput] = []
    scale_filter = (
        f"scale='min({max_long_edge},iw)':'min({max_long_edge},ih)'"
        ":force_original_aspect_ratio=decrease"
    )
    try:
        for idx, ts in enumerate(timestamps):
            _check_cancelled(cancellation_check, f"visual_qa_extract_frame_{idx}")
            frame_path = tmp_dir / f"frame_{idx:02d}.jpg"
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{ts:.3f}",
                "-i",
                str(video_path.resolve()),
                "-vf",
                scale_filter,
                "-frames:v",
                "1",
                "-q:v",
                "4",
                str(frame_path),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    shell=False,
                    check=False,
                )
            except FileNotFoundError as exc:
                msg = f"FFmpeg binary '{ffmpeg_bin}' not found for visual QA frame extraction."
                raise ValidationGateError(msg) from exc

            if proc.returncode != 0 or not frame_path.is_file():
                msg = (
                    f"FFmpeg failed extracting frame {idx} at {ts:.3f}s from "
                    f"'{video_path.name}': {proc.stderr[-300:]}"
                )
                raise ValidationGateError(msg)

            data = frame_path.read_bytes()
            mime = detect_raster_mime_type(data)
            frames.append(LLMMediaInput.from_bytes(data, mime_type=mime))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not frames:
        msg = f"No review frames extracted from video '{video_path.name}'."
        raise ValidationGateError(msg)
    return tuple(frames[:MAX_VIDEO_REVIEW_FRAMES])


def derive_applicable_checks(shot_plan: ShotPlan) -> tuple[VisualQACheckCategory, ...]:
    """Derive the applicable mandatory check categories directly from the immutable ShotPlan."""
    checks: list[VisualQACheckCategory] = []
    if shot_plan.character_blocking:
        checks.extend(
            [
                "character_presence",
                "character_position",
                "body_orientation",
                "gaze_direction",
                "physical_action_pose",
            ]
        )
        if any(b.interacting_with_props for b in shot_plan.character_blocking):
            checks.append("character_object_interaction")
    if shot_plan.prop_placements:
        checks.extend(["prop_presence", "prop_spatial_position", "prop_state"])
    if shot_plan.spatial_relationships:
        checks.append("spatial_relationships")
    checks.extend(
        [
            "environment_layout",
            "lighting_time_of_day",
            "camera_framing_composition",
            "required_visible_evidence",
        ]
    )
    if shot_plan.constraints.negative_constraints:
        checks.append("forbidden_visual_elements")
    return tuple(checks)


def adjudicate_visual_qa_verdict(
    *,
    raw_response: _ModelVisualQAResponse,
    applicable_checks: Sequence[VisualQACheckCategory],
) -> tuple[VisualQAStatus, tuple[str, ...]]:
    """Conservatively adjudicate final status from check evidence (never blind PASS)."""
    mandatory_checks = [c for c in raw_response.checks if c.mandatory]
    if not mandatory_checks:
        return "NEEDS_HUMAN_REVIEW", ()

    failed_mandatory = [c for c in mandatory_checks if c.status == "FAIL"]
    uncertain_mandatory = [c for c in mandatory_checks if c.status == "UNCERTAIN"]
    passed_mandatory = [c for c in mandatory_checks if c.status == "PASS"]

    if failed_mandatory:
        corrections = list(raw_response.corrective_instructions)
        if not corrections:
            corrections = [
                f"Fix {c.check_id}: expected {c.expected_condition} ({c.explanation})"
                for c in failed_mandatory[:4]
            ]
        return "FAIL", tuple(dict.fromkeys(c.strip() for c in corrections if c.strip()))

    if uncertain_mandatory or raw_response.overall_status == "NEEDS_HUMAN_REVIEW":
        return "NEEDS_HUMAN_REVIEW", tuple(raw_response.corrective_instructions)

    if raw_response.overall_status == "UNVERIFIED":
        return "UNVERIFIED", ()

    if raw_response.overall_status == "FAIL":
        fail_corrections = tuple(raw_response.corrective_instructions) or (raw_response.summary,)
        return "FAIL", fail_corrections

    # Require positive visible evidence on required_visible_evidence when applicable.
    returned_ids = {c.check_id for c in raw_response.checks}
    if "required_visible_evidence" in applicable_checks and (
        "required_visible_evidence" not in returned_ids
    ):
        return "NEEDS_HUMAN_REVIEW", ()

    if not passed_mandatory:
        return "NEEDS_HUMAN_REVIEW", ()

    return "PASS", ()


def _build_review_user_prompt(
    *,
    shot_plan: ShotPlan,
    narration_text: str,
    applicable_checks: Sequence[VisualQACheckCategory],
    media_type: str,
    frame_count: int,
    continuity_summary: str,
) -> str:
    payload: dict[str, Any] = {
        "narration_text": narration_text,
        "media_type": media_type,
        "attached_frame_count": frame_count,
        "is_temporal_video_sample": media_type == "video",
        "applicable_check_ids": list(applicable_checks),
        "continuity_summary": continuity_summary,
        "approved_shot_plan": shot_plan.model_dump(mode="json"),
    }
    return (
        "Inspect the attached image(s) against the approved_shot_plan and narration_text.\n"
        "Report observed_visual_evidence from the actual pixels for each applicable check.\n"
        + json.dumps(payload, sort_keys=True, ensure_ascii=True)
    )


class GeminiShotPlanVisualQAReviewer:
    """Multimodal Gemini free-tier ShotPlan visual QA reviewer using StructuredLLMGeneratorPort."""

    def __init__(
        self,
        *,
        llm: StructuredLLMGeneratorPort,
        model_registry: ModelProfileRegistry | None = None,
        profile_name: str = DEFAULT_VISUAL_QA_PROFILE,
        ffmpeg_bin: str = "ffmpeg",
        max_inline_image_bytes: int = MAX_RASTER_INLINE_BYTES,
        max_schema_repairs: int = 1,
        use_cache: bool = True,
    ) -> None:
        if max_inline_image_bytes <= 0 or max_inline_image_bytes > MAX_LLM_IMAGE_BYTES:
            msg = (
                f"max_inline_image_bytes must be in (0, {MAX_LLM_IMAGE_BYTES}], "
                f"got {max_inline_image_bytes}."
            )
            raise ValueError(msg)
        resolved_registry = model_registry or getattr(llm, "registry", None)
        validated_profile: ModelProfile | None = None
        if isinstance(resolved_registry, ModelProfileRegistry):
            validated_profile = validate_free_visual_qa_profile(
                profile_name=profile_name,
                registry=resolved_registry,
            )
        self._llm = llm
        self._registry = resolved_registry if isinstance(resolved_registry, ModelProfileRegistry) else None
        self._profile_name = profile_name
        self._validated_profile = validated_profile
        self._ffmpeg_bin = ffmpeg_bin
        self._max_inline_image_bytes = max_inline_image_bytes
        self._max_schema_repairs = max(0, min(2, max_schema_repairs))
        self._use_cache = use_cache

    @property
    def profile_name(self) -> str:
        return self._profile_name

    def _prepare_media_inputs(
        self,
        *,
        visual: SceneVisualResult,
        cancellation_check: Any | None,
    ) -> tuple[LLMMediaInput, ...]:
        if not visual.asset_path.is_file():
            msg = f"Visual asset missing on disk: {visual.asset_path}"
            raise ValidationGateError(msg)

        actual_sha = _sha256_file(visual.asset_path)
        if actual_sha != visual.sha256_hash.lower():
            msg = (
                f"Visual asset SHA-256 mismatch for scene {visual.scene_index}: "
                "file bytes on disk disagree with SceneVisualResult.sha256_hash."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "scene_index": visual.scene_index,
                    "actual_sha256": actual_sha,
                    "reported_sha256": visual.sha256_hash.lower(),
                },
            )

        if visual.media_type == "video":
            return extract_video_review_frames(
                video_path=visual.asset_path,
                duration_sec=visual.duration_sec,
                ffmpeg_bin=self._ffmpeg_bin,
                cancellation_check=cancellation_check,
            )

        raw_bytes = visual.asset_path.read_bytes()
        mime = detect_raster_mime_type(raw_bytes)
        if len(raw_bytes) > self._max_inline_image_bytes:
            resized = _resize_raster_with_ffmpeg(
                src_path=visual.asset_path,
                ffmpeg_bin=self._ffmpeg_bin,
                max_long_edge=MAX_FRAME_LONG_EDGE_PX,
                cancellation_check=cancellation_check,
            )
            return (resized,)
        return (LLMMediaInput.from_bytes(raw_bytes, mime_type=mime),)

    def _unverified_result(
        self,
        *,
        visual: SceneVisualResult,
        shot_plan: ShotPlan,
        reason: str,
        model_id: str = "",
        latency_ms: int = 0,
    ) -> ShotVisualQAResult:
        eff_model = model_id or (
            self._validated_profile.model_name
            if self._validated_profile is not None
            else self._profile_name
        )
        return ShotVisualQAResult(
            scene_index=visual.scene_index,
            shot_id=shot_plan.shot_id,
            shot_plan_sha256=shot_plan.canonical_sha256(),
            visual_sha256=visual.sha256_hash.lower(),
            reviewer_provider="gemini",
            model_id=eff_model,
            status="UNVERIFIED",
            confidence=None,
            checks=(),
            summary=reason[:800],
            corrective_instructions=(),
            regeneration_attempts=0,
            human_review_required=True,
            latency_ms=max(0, latency_ms),
            cost_usd=_ZERO_USD,
        )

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
        """Inspect actual generated pixels/frames against the immutable approved ShotPlan."""
        if visual.scene_index != shot_plan.scene_index:
            msg = (
                f"Scene index mismatch: visual.scene_index={visual.scene_index} != "
                f"shot_plan.scene_index={shot_plan.scene_index}."
            )
            raise ValidationGateError(msg)

        if self._registry is not None:
            self._validated_profile = validate_free_visual_qa_profile(
                profile_name=self._profile_name,
                registry=self._registry,
            )

        _check_cancelled(cancellation_check, f"visual_qa_scene_{visual.scene_index}")

        try:
            media_inputs = self._prepare_media_inputs(
                visual=visual,
                cancellation_check=cancellation_check,
            )
        except SecurityViolationError:
            raise
        except ValidationGateError as exc:
            if exc.context.get("cancelled") is True:
                raise
            logger.warning(
                "visual_qa_media_unreadable",
                scene_index=visual.scene_index,
                shot_id=shot_plan.shot_id,
                error=str(exc)[:300],
            )
            return self._unverified_result(
                visual=visual,
                shot_plan=shot_plan,
                reason=f"Visual QA UNVERIFIED (media preparation failed): {exc}",
            )

        applicable_checks = derive_applicable_checks(shot_plan)
        user_prompt = _build_review_user_prompt(
            shot_plan=shot_plan,
            narration_text=narration_text,
            applicable_checks=applicable_checks,
            media_type=visual.media_type,
            frame_count=len(media_inputs),
            continuity_summary=continuity_summary,
        )

        try:
            gen = self._llm.generate_structured(
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                profile_name=self._profile_name,
                response_model=_ModelVisualQAResponse,
                system_prompt=_VISUAL_QA_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                max_repair_attempts=self._max_schema_repairs,
                use_cache=self._use_cache,
                media_inputs=media_inputs,
            )
        except QuotaExceededError as exc:
            logger.warning(
                "visual_qa_quota_exhausted_unverified",
                scene_index=visual.scene_index,
                shot_id=shot_plan.shot_id,
                profile_name=self._profile_name,
            )
            return self._unverified_result(
                visual=visual,
                shot_plan=shot_plan,
                reason=(
                    "Visual QA UNVERIFIED: Gemini free-tier quota exhausted (HTTP 429); "
                    f"manual contact-sheet review required ({exc})."
                ),
                latency_ms=int(exc.context.get("latency_ms", 0)),
            )
        except (TransientProviderError, BudgetEnforcementError, ValidationGateError) as exc:
            logger.warning(
                "visual_qa_reviewer_unavailable",
                scene_index=visual.scene_index,
                shot_id=shot_plan.shot_id,
                error_type=type(exc).__name__,
                error=str(exc)[:300],
            )
            return self._unverified_result(
                visual=visual,
                shot_plan=shot_plan,
                reason=f"Visual QA UNVERIFIED ({type(exc).__name__}): {exc}",
                latency_ms=int(exc.context.get("latency_ms", 0)),
            )

        final_status, corrections = adjudicate_visual_qa_verdict(
            raw_response=gen.parsed,
            applicable_checks=applicable_checks,
        )
        logger.info(
            "visual_qa_scene_reviewed",
            scene_index=visual.scene_index,
            shot_id=shot_plan.shot_id,
            visual_sha256=visual.sha256_hash[:12],
            status=final_status,
            image_count=len(media_inputs),
            input_tokens=gen.total_input_tokens,
            output_tokens=gen.total_output_tokens,
            latency_ms=gen.total_latency_ms,
        )
        return ShotVisualQAResult(
            scene_index=visual.scene_index,
            shot_id=shot_plan.shot_id,
            shot_plan_sha256=shot_plan.canonical_sha256(),
            visual_sha256=visual.sha256_hash.lower(),
            reviewer_provider=gen.provider,
            model_id=gen.model_name,
            model_version=gen.profile_name,
            status=final_status,
            confidence=gen.parsed.confidence,
            checks=gen.parsed.checks,
            summary=gen.parsed.summary,
            corrective_instructions=corrections,
            regeneration_attempts=0,
            human_review_required=True,
            input_tokens=gen.total_input_tokens,
            output_tokens=gen.total_output_tokens,
            latency_ms=gen.total_latency_ms,
            cost_usd=gen.total_cost_usd,
        )
