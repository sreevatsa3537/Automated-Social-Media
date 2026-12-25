"""Deterministic ScenePlanner translating ProductionPackageV1 into exact render timing plans.

Mathematical guarantee for A/V sync:
For scenes 0..N-1 with narration durations d_i and incoming xfade durations t_i (where t_0 = 0
and t_i = 0 for hard 'cut' transitions):
- Visual clip duration v_i = d_i + t_{i+1} for i < N - 1, and v_{N-1} = d_{N-1}.
- Cumulative xfade offset_k = sum(d_0 ... d_{k-1}) (exact narration start time of scene k).
- Total video duration = sum(v_i) - sum(t_i) == sum(d_i) == total narration duration (0ms drift).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from media_platform.contracts.production_package import ProductionPackageV1
from media_platform.core.errors import ValidationGateError

DEFAULT_XFADE_DURATION_SEC = 0.25
MIN_SUBTITLE_MARGIN_V = 420


class PlannedScene(BaseModel):
    """Normalized scene directive with deterministic seed and transition duration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    narration_text: str = Field(min_length=1, max_length=1200)
    visual_prompt: str = Field(min_length=1, max_length=1200)
    camera_motion: Literal["static", "zoom_in", "zoom_out", "pan_left", "pan_right"]
    transition_in: Literal["cut", "fade", "dissolve"]
    xfade_transition_name: Literal["fade", "dissolve"] | None = None
    min_duration_sec: float = Field(gt=0.0, le=30.0)
    visual_seed: int = Field(ge=0)


class SceneTiming(BaseModel):
    """Exact resolved audio/visual timing for one scene after TTS durations are measured."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    audio_start_sec: float = Field(ge=0.0)
    audio_duration_sec: float = Field(gt=0.0)
    visual_duration_sec: float = Field(gt=0.0)
    transition_in_sec: float = Field(ge=0.0)
    xfade_offset_sec: float | None = Field(default=None, ge=0.0)


class SceneBuildPlan(BaseModel):
    """Deterministic production plan derived strictly from a `ProductionPackageV1`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: uuid.UUID
    channel_id: uuid.UUID
    source_reference_id: str
    package_sha256: str = Field(min_length=64, max_length=64)
    voice_id: str
    bgm_mood: str
    target_lufs: float
    subtitle_margin_v: int = Field(ge=MIN_SUBTITLE_MARGIN_V, le=900)
    scenes: tuple[PlannedScene, ...] = Field(min_length=1)


def compute_scene_timings(
    audio_durations_sec: Sequence[float],
    transitions_in: Sequence[Literal["cut", "fade", "dissolve"]],
    *,
    default_xfade_sec: float = DEFAULT_XFADE_DURATION_SEC,
) -> tuple[tuple[SceneTiming, ...], float]:
    """Compute exact zero-drift visual clip durations and cumulative xfade offsets.

    Returns `(scene_timings, total_duration_sec)` where `total_duration_sec == sum(audio_durations)`.
    """
    if not audio_durations_sec:
        msg = "At least one scene duration is required."
        raise ValidationGateError(msg)
    if len(audio_durations_sec) != len(transitions_in):
        msg = "audio_durations_sec and transitions_in must have equal length."
        raise ValidationGateError(msg)
    if default_xfade_sec < 0.0:
        msg = "default_xfade_sec must be >= 0."
        raise ValueError(msg)

    durations = [float(d) for d in audio_durations_sec]
    if any(d <= 0.0 for d in durations):
        msg = "Every scene audio duration must be strictly positive."
        raise ValidationGateError(msg)

    n = len(durations)
    trans_secs: list[float] = [0.0] * n
    for idx in range(1, n):
        if transitions_in[idx] == "cut" or default_xfade_sec == 0.0:
            trans_secs[idx] = 0.0
        else:
            # Cap transition to 1/3 of the shorter adjacent scene so xfade never overruns a clip.
            max_safe = min(durations[idx - 1], durations[idx]) / 3.0
            trans_secs[idx] = round(min(default_xfade_sec, max_safe), 4)

    timings: list[SceneTiming] = []
    audio_cursor = 0.0
    for idx in range(n):
        d_i = durations[idx]
        next_overlap = trans_secs[idx + 1] if idx + 1 < n else 0.0
        visual_dur = round(d_i + next_overlap, 4)
        xfade_offset = round(audio_cursor, 4) if idx > 0 and trans_secs[idx] > 0.0 else None
        timings.append(
            SceneTiming(
                scene_index=idx,
                audio_start_sec=round(audio_cursor, 4),
                audio_duration_sec=round(d_i, 4),
                visual_duration_sec=visual_dur,
                transition_in_sec=trans_secs[idx],
                xfade_offset_sec=xfade_offset,
            )
        )
        audio_cursor += d_i

    total_duration = round(sum(durations), 4)
    return tuple(timings), total_duration


class ScenePlanner:
    """Validates `ProductionPackageV1` scenes and compiles a deterministic `SceneBuildPlan`."""

    def plan(self, package: ProductionPackageV1) -> SceneBuildPlan:
        """Build a deterministic `SceneBuildPlan` from `ProductionPackageV1`."""
        if package.audio_mix.subtitle_margin_v < MIN_SUBTITLE_MARGIN_V:
            msg = (
                f"subtitle_margin_v ({package.audio_mix.subtitle_margin_v}) is below "
                f"Shorts/Reels safe-zone floor ({MIN_SUBTITLE_MARGIN_V})."
            )
            raise ValidationGateError(msg)

        expected_indices = list(range(len(package.scenes)))
        actual_indices = [s.scene_index for s in package.scenes]
        if actual_indices != expected_indices:
            msg = (
                f"ProductionPackageV1 scenes must be contiguously indexed 0..{len(package.scenes) - 1}, "
                f"got {actual_indices}."
            )
            raise ValidationGateError(msg, context={"scene_indices": actual_indices})

        pkg_sha = package.canonical_sha256()
        planned: list[PlannedScene] = []
        for scene in package.scenes:
            seed_digest = hashlib.sha256(
                f"{pkg_sha}:{scene.scene_index}:{scene.visual_prompt}".encode()
            ).digest()
            seed_int = int.from_bytes(seed_digest[:4], "big")
            xfade_name: Literal["fade", "dissolve"] | None = (
                None if scene.transition_in == "cut" else scene.transition_in
            )
            planned.append(
                PlannedScene(
                    scene_index=scene.scene_index,
                    narration_text=scene.narration_text.strip(),
                    visual_prompt=scene.visual_prompt.strip(),
                    camera_motion=scene.camera_motion,
                    transition_in=scene.transition_in,
                    xfade_transition_name=xfade_name,
                    min_duration_sec=scene.min_duration_sec,
                    visual_seed=seed_int,
                )
            )

        return SceneBuildPlan(
            workspace_id=package.workspace_id,
            channel_id=package.channel_id,
            source_reference_id=package.source_reference_id,
            package_sha256=pkg_sha,
            voice_id=package.audio_mix.voice_id,
            bgm_mood=package.audio_mix.bgm_mood,
            target_lufs=package.audio_mix.target_lufs,
            subtitle_margin_v=package.audio_mix.subtitle_margin_v,
            scenes=tuple(planned),
        )
