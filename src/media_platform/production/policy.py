"""Coherent maximum production-duration and scene-count policy (hard <=300s film cap)."""

from __future__ import annotations

import re
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field, model_validator

from media_platform.core.constants import MAX_FILM_DURATION_FLOAT
from media_platform.core.errors import ValidationGateError
from media_platform.production.schemas import SceneBuildPlan

_WORD_RE = re.compile(r"\S+")


class ProductionDurationPolicy(BaseModel):
    """Configurable internal policy bounding scene count, scene duration, and total film length.

    Hard invariant: NO configuration, destination override, or package can exceed
    `MAX_FILM_DURATION_FLOAT` (300.0 seconds = 5 minutes).

    Evaluated at three checkpoints:
    1. Preflight (`validate_preflight`) before TTS/visuals/mix/render.
    2. Post-TTS (`validate_resolved_timings`) on measured speech durations.
    3. Final rendered MP4 (`TechnicalQAGate`) via independent `ffprobe` inspection.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_total_duration_sec: float = Field(default=60.0, gt=0.0, le=MAX_FILM_DURATION_FLOAT)
    max_scene_duration_sec: float = Field(default=20.0, gt=0.0, le=120.0)
    max_scene_count: int = Field(default=20, ge=1, le=50)
    preflight_words_per_second: float = Field(default=2.65, gt=0.5, le=6.0)
    destination_max_durations_sec: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_policy_bounds(self) -> ProductionDurationPolicy:
        if self.max_total_duration_sec > MAX_FILM_DURATION_FLOAT:
            msg = (
                f"max_total_duration_sec ({self.max_total_duration_sec}s) cannot exceed "
                f"hard film cap ({MAX_FILM_DURATION_FLOAT}s)."
            )
            raise ValueError(msg)
        if self.max_scene_duration_sec > self.max_total_duration_sec:
            msg = (
                f"max_scene_duration_sec ({self.max_scene_duration_sec}s) cannot exceed "
                f"max_total_duration_sec ({self.max_total_duration_sec}s)."
            )
            raise ValueError(msg)
        for dest, limit in self.destination_max_durations_sec.items():
            if not dest.strip() or limit <= 0.0 or limit > MAX_FILM_DURATION_FLOAT:
                msg = (
                    f"Invalid destination duration policy entry: '{dest}': {limit} "
                    f"(must be in (0, {MAX_FILM_DURATION_FLOAT}])."
                )
                raise ValueError(msg)
        return self

    def effective_max_total_duration_sec(
        self,
        destination: str | None = None,
        *,
        package_max_duration_sec: float | None = None,
    ) -> float:
        """Resolve effective total duration cap (never exceeding `MAX_FILM_DURATION_FLOAT`)."""
        cap = min(self.max_total_duration_sec, MAX_FILM_DURATION_FLOAT)
        if package_max_duration_sec is not None:
            cap = min(cap, max(0.0, float(package_max_duration_sec)))
        if destination is None or not destination.strip():
            return cap
        key = destination.strip().lower()
        dest_limit = self.destination_max_durations_sec.get(key)
        if dest_limit is None:
            return cap
        return min(cap, dest_limit)

    def estimate_scene_durations(
        self,
        plan: SceneBuildPlan,
        *,
        tail_pad_sec: float = 0.25,
    ) -> list[float]:
        """Estimate per-scene slot durations prior to TTS synthesis."""
        estimated: list[float] = []
        for scene in plan.scenes:
            words = len(_WORD_RE.findall(scene.narration_text))
            speech_est = max(1.2, words / self.preflight_words_per_second)
            slot_est = round(max(scene.min_duration_sec, speech_est + tail_pad_sec), 3)
            estimated.append(slot_est)
        return estimated

    def validate_preflight(
        self,
        plan: SceneBuildPlan,
        *,
        tail_pad_sec: float = 0.25,
        destination: str | None = None,
    ) -> list[float]:
        """Enforce scene count, min duration, and estimated total duration before TTS."""
        if len(plan.scenes) > self.max_scene_count:
            msg = (
                f"Production duration policy rejected plan: {len(plan.scenes)} scenes exceeds "
                f"max_scene_count ({self.max_scene_count})."
            )
            raise ValidationGateError(
                msg,
                context={
                    "stage": "preflight",
                    "scene_count": len(plan.scenes),
                    "max_scene_count": self.max_scene_count,
                },
            )

        estimated = self.estimate_scene_durations(plan, tail_pad_sec=tail_pad_sec)
        effective_total_cap = self.effective_max_total_duration_sec(
            destination,
            package_max_duration_sec=float(plan.max_film_duration_sec),
        )

        for scene, est_dur in zip(plan.scenes, estimated, strict=True):
            if scene.min_duration_sec > self.max_scene_duration_sec:
                msg = (
                    f"Production duration policy rejected scene {scene.scene_index} at preflight: "
                    f"min_duration_sec ({scene.min_duration_sec:.3f}s) exceeds "
                    f"max_scene_duration_sec ({self.max_scene_duration_sec:.3f}s)."
                )
                raise ValidationGateError(
                    msg,
                    context={
                        "stage": "preflight",
                        "scene_index": scene.scene_index,
                        "min_duration_sec": scene.min_duration_sec,
                        "max_scene_duration_sec": self.max_scene_duration_sec,
                    },
                )
            if est_dur > self.max_scene_duration_sec:
                msg = (
                    f"Production duration policy rejected scene {scene.scene_index} at preflight: "
                    f"estimated duration ({est_dur:.3f}s) exceeds "
                    f"max_scene_duration_sec ({self.max_scene_duration_sec:.3f}s)."
                )
                raise ValidationGateError(
                    msg,
                    context={
                        "stage": "preflight",
                        "scene_index": scene.scene_index,
                        "estimated_duration_sec": est_dur,
                        "max_scene_duration_sec": self.max_scene_duration_sec,
                    },
                )

        est_total = round(sum(estimated), 3)
        if est_total > effective_total_cap:
            msg = (
                f"Production duration policy rejected plan at preflight: estimated total "
                f"duration ({est_total:.3f}s) exceeds limit ({effective_total_cap:.3f}s)."
            )
            raise ValidationGateError(
                msg,
                context={
                    "stage": "preflight",
                    "estimated_total_duration_sec": est_total,
                    "max_total_duration_sec": effective_total_cap,
                    "destination": destination,
                },
            )
        return estimated

    def validate_resolved_timings(
        self,
        slot_durations_sec: Sequence[float],
        *,
        destination: str | None = None,
        package_max_duration_sec: float | None = None,
    ) -> float:
        """Revalidate measured post-TTS slot durations before visual/audio/render stages."""
        if len(slot_durations_sec) > self.max_scene_count:
            msg = (
                f"Production duration policy rejected post-TTS plan: {len(slot_durations_sec)} "
                f"scenes exceeds max_scene_count ({self.max_scene_count})."
            )
            raise ValidationGateError(
                msg,
                context={
                    "stage": "post_tts",
                    "scene_count": len(slot_durations_sec),
                    "max_scene_count": self.max_scene_count,
                },
            )

        effective_total_cap = self.effective_max_total_duration_sec(
            destination,
            package_max_duration_sec=package_max_duration_sec,
        )
        for idx, slot in enumerate(slot_durations_sec):
            if slot <= 0.0:
                msg = f"Resolved duration for scene {idx} must be > 0, got {slot}."
                raise ValidationGateError(msg)
            if slot > self.max_scene_duration_sec:
                msg = (
                    f"Production duration policy rejected scene {idx} after TTS: "
                    f"actual slot duration ({slot:.3f}s) exceeds "
                    f"max_scene_duration_sec ({self.max_scene_duration_sec:.3f}s)."
                )
                raise ValidationGateError(
                    msg,
                    context={
                        "stage": "post_tts",
                        "scene_index": idx,
                        "actual_duration_sec": slot,
                        "max_scene_duration_sec": self.max_scene_duration_sec,
                    },
                )

        total_dur = round(sum(slot_durations_sec), 3)
        if total_dur > effective_total_cap:
            msg = (
                f"Production duration policy rejected render after TTS: actual total "
                f"duration ({total_dur:.3f}s) exceeds limit ({effective_total_cap:.3f}s)."
            )
            raise ValidationGateError(
                msg,
                context={
                    "stage": "post_tts",
                    "actual_total_duration_sec": total_dur,
                    "max_total_duration_sec": effective_total_cap,
                    "destination": destination,
                },
            )
        return total_dur


DEFAULT_DURATION_POLICY = ProductionDurationPolicy()

FILM_DURATION_POLICY = ProductionDurationPolicy(
    max_total_duration_sec=MAX_FILM_DURATION_FLOAT,
    max_scene_duration_sec=30.0,
    max_scene_count=20,
    destination_max_durations_sec={
        "youtube_shorts": 60.0,
        "instagram_reels": 90.0,
        "film": MAX_FILM_DURATION_FLOAT,
    },
)
