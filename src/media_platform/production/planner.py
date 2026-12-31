"""Deterministic ScenePlanner, duration policy enforcement, and cumulative xfade offset math."""

from __future__ import annotations

from collections.abc import Sequence

from media_platform.contracts.production_package import (
    NarratorVoiceConfig,
    ProductionPackage,
    ProductionPackageV2,
    SceneContinuityMetadata,
    SceneDirectiveV2,
    VisualContinuitySpec,
)
from media_platform.contracts.shot_plan import ShotPlan
from media_platform.core.constants import MAX_FILM_DURATION_SEC
from media_platform.core.errors import ValidationGateError
from media_platform.production.policy import DEFAULT_DURATION_POLICY, ProductionDurationPolicy
from media_platform.production.schemas import PlannedScene, SceneBuildPlan
from media_platform.production.visual_prompt import compile_shot_plan_visual_prompt

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30
DEFAULT_TRANSITION_SEC = 0.35
DEFAULT_SCENE_TAIL_PAD_SEC = 0.25


def compute_xfade_offsets(
    clip_durations: Sequence[float],
    transition_durations: Sequence[float],
) -> list[float]:
    """Compute cumulative FFmpeg xfade offsets preventing A/V timeline drift."""
    if not clip_durations:
        msg = "clip_durations must be non-empty."
        raise ValidationGateError(msg)
    if len(clip_durations) != len(transition_durations):
        msg = "clip_durations and transition_durations must have identical length."
        raise ValidationGateError(msg)

    for idx, dur in enumerate(clip_durations):
        if dur <= 0.0:
            msg = f"Clip {idx} duration must be > 0, got {dur}."
            raise ValidationGateError(msg)

    cumulative = float(clip_durations[0])
    offsets: list[float] = []

    for idx in range(1, len(clip_durations)):
        trans = float(transition_durations[idx])
        clip_d = float(clip_durations[idx])
        if trans < 0.0:
            msg = f"Transition duration at index {idx} cannot be negative: {trans}."
            raise ValidationGateError(msg)
        if trans > 0.0 and (trans >= cumulative or trans >= clip_d):
            msg = (
                f"Transition duration {trans}s at scene {idx} must be strictly less than "
                f"both cumulative duration ({cumulative}s) and clip duration ({clip_d}s)."
            )
            raise ValidationGateError(msg)

        offset = round(cumulative - trans, 4)
        offsets.append(offset)
        cumulative = round(offset + clip_d, 4)

    return offsets


def resolve_scene_timings(
    plan: SceneBuildPlan,
    voice_durations_sec: Sequence[float],
    *,
    tail_pad_sec: float = DEFAULT_SCENE_TAIL_PAD_SEC,
    duration_policy: ProductionDurationPolicy | None = DEFAULT_DURATION_POLICY,
    destination: str | None = None,
) -> tuple[list[float], list[float], list[float], list[float]]:
    """Align visual clip durations and xfade overlaps to voice slot durations with 0ms A/V drift.

    Enforces `duration_policy` even if `plan` was constructed manually outside `ScenePlanner`.
    """
    if len(voice_durations_sec) != len(plan.scenes):
        msg = f"Expected {len(plan.scenes)} voice durations, got {len(voice_durations_sec)}."
        raise ValidationGateError(msg)
    if tail_pad_sec < 0.0:
        msg = f"tail_pad_sec must be >= 0, got {tail_pad_sec}."
        raise ValueError(msg)

    slot_durations: list[float] = []
    for scene, voice_dur in zip(plan.scenes, voice_durations_sec, strict=True):
        if voice_dur <= 0.0:
            msg = f"Voice duration for scene {scene.scene_index} must be > 0, got {voice_dur}."
            raise ValidationGateError(msg)
        slot = round(max(scene.min_duration_sec, voice_dur + tail_pad_sec), 3)
        slot_durations.append(slot)

    if duration_policy is not None:
        duration_policy.validate_resolved_timings(
            slot_durations,
            destination=destination,
            package_max_duration_sec=float(plan.max_film_duration_sec),
        )

    effective_transitions: list[float] = [0.0]
    for idx in range(1, len(plan.scenes)):
        req_trans = plan.scenes[idx].transition_duration_sec
        max_safe = min(slot_durations[idx - 1], slot_durations[idx]) * 0.35
        eff = round(min(req_trans, max_safe), 3) if req_trans > 0.0 else 0.0
        effective_transitions.append(eff)

    clip_durations: list[float] = []
    for idx, slot in enumerate(slot_durations):
        overlap_next = effective_transitions[idx + 1] if idx + 1 < len(slot_durations) else 0.0
        clip_durations.append(round(slot + overlap_next, 3))

    offsets = compute_xfade_offsets(clip_durations, effective_transitions)
    return slot_durations, clip_durations, effective_transitions, offsets


class ScenePlanner:
    """Pure deterministic planner transforming ProductionPackageV1/V2 into a SceneBuildPlan."""

    def __init__(
        self,
        *,
        width: int = DEFAULT_WIDTH,
        height: int = DEFAULT_HEIGHT,
        fps: int = DEFAULT_FPS,
        default_transition_sec: float = DEFAULT_TRANSITION_SEC,
        duration_policy: ProductionDurationPolicy | None = None,
    ) -> None:
        if width < 360 or height < 640 or width % 2 != 0 or height % 2 != 0:
            msg = f"Render dimensions must be even and >= 360x640, got {width}x{height}."
            raise ValidationGateError(msg)
        if fps < 24 or fps > 60:
            msg = f"Render FPS must be in [24, 60], got {fps}."
            raise ValidationGateError(msg)
        if default_transition_sec < 0.0 or default_transition_sec > 1.5:
            msg = f"default_transition_sec must be in [0.0, 1.5], got {default_transition_sec}."
            raise ValidationGateError(msg)

        self._width = width
        self._height = height
        self._fps = fps
        self._default_transition_sec = default_transition_sec
        self._duration_policy = duration_policy or DEFAULT_DURATION_POLICY

    @property
    def duration_policy(self) -> ProductionDurationPolicy:
        return self._duration_policy

    def plan(
        self,
        package: ProductionPackage,
        *,
        destination: str | None = None,
    ) -> SceneBuildPlan:
        """Validate and compile a ProductionPackageV1 or V2 into a deterministic SceneBuildPlan."""
        ordered = sorted(package.scenes, key=lambda s: s.scene_index)
        expected_indices = list(range(len(ordered)))
        actual_indices = [s.scene_index for s in ordered]
        if actual_indices != expected_indices:
            msg = (
                f"ProductionPackage scene_index values must be contiguous 0..{len(ordered) - 1}, "
                f"got {actual_indices}."
            )
            raise ValidationGateError(msg)

        shots_by_scene: dict[int, ShotPlan] | None = None
        if isinstance(package, ProductionPackageV2) and package.shot_plan_batch is not None:
            shot_indices = [s.scene_index for s in package.shot_plan_batch.shots]
            if shot_indices != expected_indices:
                msg = (
                    f"ProductionPackageV2 shot_plan_batch scene_index mapping ({shot_indices}) "
                    f"does not match package scenes ({expected_indices})."
                )
                raise ValidationGateError(msg)
            shots_by_scene = {s.scene_index: s for s in package.shot_plan_batch.shots}

        planned_scenes: list[PlannedScene] = []
        for idx, scene in enumerate(ordered):
            if idx == 0 or scene.transition_in == "cut":
                trans_sec = 0.0
            else:
                trans_sec = round(min(self._default_transition_sec, scene.min_duration_sec * 0.25), 3)

            scene_continuity: SceneContinuityMetadata | None
            if isinstance(scene, SceneDirectiveV2):
                scene_speaker = scene.speaker
                scene_continuity = scene.continuity
            else:
                scene_speaker = "NARRATOR"
                scene_continuity = None

            matched_shot: ShotPlan | None = None
            if shots_by_scene is not None:
                matched_shot = shots_by_scene.get(scene.scene_index)
                if matched_shot is None:
                    msg = f"Missing ShotPlan for scene_index={scene.scene_index}."
                    raise ValidationGateError(msg)
                resolved_visual_prompt = compile_shot_plan_visual_prompt(matched_shot)[:4000]
            else:
                resolved_visual_prompt = scene.visual_prompt.strip()

            planned_scenes.append(
                PlannedScene(
                    scene_index=scene.scene_index,
                    speaker=scene_speaker,
                    narration_text=scene.narration_text.strip(),
                    visual_prompt=resolved_visual_prompt,
                    camera_motion=scene.camera_motion,
                    transition_in=scene.transition_in,
                    min_duration_sec=scene.min_duration_sec,
                    transition_duration_sec=trans_sec,
                    continuity=scene_continuity,
                    shot_plan=matched_shot,
                )
            )

        narrator: NarratorVoiceConfig | None
        character_voices: dict[str, NarratorVoiceConfig]
        visual_continuity: VisualContinuitySpec | None
        target_duration_sec: int | None
        if isinstance(package, ProductionPackageV2):
            voice_id = package.narrator.voice_profile_id
            narrator = package.narrator
            character_voices = dict(package.character_voices)
            visual_continuity = package.visual_continuity
            target_duration_sec = package.target_duration_sec
            max_film_dur = min(MAX_FILM_DURATION_SEC, package.max_film_duration_sec)
        else:
            voice_id = package.audio_mix.voice_id
            narrator = None
            character_voices = {}
            visual_continuity = None
            target_duration_sec = None
            max_film_dur = MAX_FILM_DURATION_SEC

        plan = SceneBuildPlan(
            workspace_id=package.workspace_id,
            channel_id=package.channel_id,
            source_reference_id=package.source_reference_id,
            package_schema_version=package.schema_version,
            production_package_sha256=package.canonical_sha256(),
            width=self._width,
            height=self._height,
            fps=self._fps,
            voice_id=voice_id,
            narrator=narrator,
            character_voices=character_voices,
            visual_continuity=visual_continuity,
            target_duration_sec=target_duration_sec,
            max_film_duration_sec=max_film_dur,
            bgm_mood=package.audio_mix.bgm_mood,
            target_lufs=package.audio_mix.target_lufs,
            subtitle_margin_v=package.audio_mix.subtitle_margin_v,
            scenes=tuple(planned_scenes),
        )
        self._duration_policy.validate_preflight(
            plan,
            tail_pad_sec=DEFAULT_SCENE_TAIL_PAD_SEC,
            destination=destination,
        )
        return plan
