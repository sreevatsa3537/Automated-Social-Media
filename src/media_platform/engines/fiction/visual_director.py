"""VisualDirector: structured ShotPlan generation, spatial validation & approval service.

Transforms a validated `EpisodeScriptDraft` + `StoryBibleSnapshot` + `ProductionPackageV2` into
deterministic, contract-validated `ShotPlanBatch` blueprints using ONLY the injected
`StructuredLLMGeneratorPort` (zero direct SDK calls, zero DB/HTTP/FFmpeg coupling).

Zero-investment & reliability invariants:
- Uses caller-supplied `profile_name` (e.g., `gemini_free`) without hardcoding model IDs.
- Generates sequentially in small chunks of at most `MAX_SHOTS_PER_CHUNK = 2` shots per request
  to stay comfortably within configured free-tier output-token budgets.
- Never overrides the profile's `max_output_tokens` ceiling.
- Never retries `QuotaExceededError` (HTTP 429), `TransientProviderError`, or
  `BudgetEnforcementError` internally; propagates them cleanly for queue/operator handling.
- Runs deterministic `validate_shot_plan()` on every generated shot:
  - `VALID` -> automatically derives hash-bound `ShotPlanApproval`.
  - `INVALID` -> allows at most one bounded corrective generation for the affected chunk.
  - `UNRESOLVED` -> fails closed with diagnostics (never silently treated as valid).
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from media_platform.contracts.production_package import (
    ProductionPackageV2,
    PropStateSnapshot,
    SceneDirectiveV2,
    VisualContinuitySpec,
)
from media_platform.contracts.shot_plan import (
    SceneContractReport,
    ShotPlan,
    ShotPlanApproval,
    ShotPlanBatch,
    SpatialRelationship,
    build_shot_plan_approval,
)
from media_platform.contracts.shot_validation import (
    ShotValidationContext,
    validate_shot_plan,
)
from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.engines.fiction.schemas import (
    EpisodeScriptDraft,
    PropRecord,
    ScriptBeat,
    StoryBibleSnapshot,
)
from media_platform.ports.llm import StructuredLLMGeneratorPort

logger = get_logger(__name__)

MAX_SHOTS_PER_CHUNK = 2
MAX_SEMANTIC_REPAIR_ATTEMPTS = 1
MAX_SCHEMA_REPAIR_ATTEMPTS = 1

_ZERO_USD = Decimal("0.000000")
_SLUG_SAFE_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_ACTION_NARRATIVE_FUNCTIONS = frozenset(
    {"discovery", "escalation", "decision", "consequence", "reversal", "payoff"}
)

_VISUAL_DIRECTOR_SYSTEM_PROMPT = (
    "You are a film Visual Director converting validated script beats into exact, machine-readable "
    "ShotPlan blueprints (ShotPlanBatch JSON).\n"
    "Rules:\n"
    "1. Understand the narration and intended dramatic event. Narration, Story Bible state, and "
    "structured continuity metadata ALWAYS take precedence over the beat's legacy visual_prompt "
    "(which is secondary creative context only).\n"
    "2. Identify every visible character and tracked prop required to depict the event.\n"
    "3. Place every character explicitly (position_in_scene, body_orientation, gaze_direction, "
    "pose, physical_action, wardrobe_anchor matching canonical visual_signature).\n"
    "4. Place every tracked prop with exact spatial_location, exact ledger state, and explicit "
    "interaction_mode.\n"
    "5. Express key spatial facts using ONLY allowed SpatialRelationType values "
    "(left_of, right_of, above, below, beneath, behind, in_front_of, inside, outside, "
    "adjacent_to, near, touching, holding, looking_at, reaching_towards, on_top_of, facing, "
    "leaning_against) and distinguish coordinate_frame='SCENE' (3D world space) vs "
    "coordinate_frame='CAMERA' (screen left/right/foreground).\n"
    "6. Use ONLY listed canonical character IDs, active prop IDs, and allowed environment entities "
    "inside spatial_relationships — never invent unintroduced entities.\n"
    "7. Specify explicit camera composition (shot_size, camera_angle, camera_position, "
    "subject_framing, foreground, midground, background, focus_hierarchy, camera_motion).\n"
    "8. Specify concrete required_visual_evidence proving the narrated event happened on screen.\n"
    "9. Preserve location_id, environment_type, time_of_day, lighting, and wardrobe continuity "
    "unless the beat specifies an explicit transition_reason.\n"
    "10. Never produce a static portrait when the narrative requires physical action.\n"
    "11. Produce EXACTLY one ShotPlan per requested beat using the exact episode_number, "
    "scene_index, shot_id, and script_beat_id provided. Return strict ShotPlanBatch JSON only."
)


def build_deterministic_shot_id(
    *,
    series_slug: str,
    episode_number: int,
    scene_index: int,
    plan_version: int = 1,
) -> str:
    """Build a stable, schema-safe shot identifier for one episode scene."""
    clean_slug = _SLUG_SAFE_RE.sub("-", series_slug.strip()).strip("-") or "series"
    return f"{clean_slug[:48]}:ep{episode_number:03d}:s{scene_index:02d}:v{plan_version}"


def build_script_beat_id(*, episode_number: int, scene_index: int) -> str:
    """Build a deterministic script beat identifier."""
    return f"ep{episode_number:03d}_beat_{scene_index:02d}"


class VisualDirectorResult(BaseModel):
    """Structured output of VisualDirector keeping approval metadata separate from ShotPlans."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    shot_plan_batch: ShotPlanBatch
    validation_reports: tuple[SceneContractReport, ...]
    approvals: tuple[ShotPlanApproval, ...]
    total_input_tokens: int = Field(default=0, ge=0)
    total_output_tokens: int = Field(default=0, ge=0)
    total_latency_ms: int = Field(default=0, ge=0)
    total_cost_usd: Decimal = Field(default=_ZERO_USD, ge=Decimal("0"))
    chunks_executed: int = Field(ge=1)
    semantic_repairs_used: int = Field(default=0, ge=0)


def _evolve_prop_ledgers_by_scene(
    draft: EpisodeScriptDraft,
    scenes_by_index: Mapping[int, SceneDirectiveV2],
) -> dict[int, dict[str, PropStateSnapshot]]:
    """Compute exact per-scene prop state ledgers from `draft.initial_props` and `prop_changes`."""
    ledger: dict[str, PropRecord] = {p.prop_id: p for p in draft.initial_props}
    per_scene: dict[int, dict[str, PropStateSnapshot]] = {}

    for beat in sorted(draft.beats, key=lambda b: b.scene_index):
        for pchange in beat.prop_changes:
            if pchange.prop_id in ledger:
                cur = ledger[pchange.prop_id]
                ledger[pchange.prop_id] = cur.model_copy(
                    update={
                        "state": pchange.new_state,
                        "location_id": pchange.new_location_id or cur.location_id,
                        "holder": (
                            pchange.new_holder if pchange.new_holder is not None else cur.holder
                        ),
                        "last_changed_scene_index": beat.scene_index,
                        "last_change_reason": pchange.reason.strip(),
                    }
                )
        snaps: dict[str, PropStateSnapshot] = {
            pid: PropStateSnapshot(
                prop_id=rec.prop_id,
                description=rec.description,
                location_id=rec.location_id,
                state=rec.state,
                holder=rec.holder,
            )
            for pid, rec in ledger.items()
        }
        directive = scenes_by_index.get(beat.scene_index)
        if directive is not None and directive.continuity is not None:
            for ps in directive.continuity.prop_states:
                snaps.setdefault(ps.prop_id, ps)
        per_scene[beat.scene_index] = snaps
    return per_scene


def _collect_authoritative_environment_entities(
    *,
    beat: ScriptBeat,
    scene_directive: SceneDirectiveV2,
    visual_continuity: VisualContinuitySpec | None,
    extra_environment_entities: Collection[str],
) -> frozenset[str]:
    """Assemble authoritative environment entity identifiers without inventing missing facts."""
    entities: set[str] = set()
    if visual_continuity is not None:
        if visual_continuity.primary_location_id.strip():
            entities.add(visual_continuity.primary_location_id.strip())
        for detail in visual_continuity.recurring_environment_details:
            if detail.strip():
                entities.add(detail.strip())
    if scene_directive.continuity is not None and scene_directive.continuity.location_id.strip():
        entities.add(scene_directive.continuity.location_id.strip())
    if beat.location_id.strip():
        entities.add(beat.location_id.strip())
    for ent in extra_environment_entities:
        if ent.strip():
            entities.add(ent.strip())
    return frozenset(entities)


def _compact_previous_shot_summary(shot: ShotPlan) -> dict[str, Any]:
    return {
        "shot_id": shot.shot_id,
        "scene_index": shot.scene_index,
        "location_id": shot.continuity.location_id,
        "environment_type": shot.continuity.environment_type,
        "time_of_day": shot.continuity.time_of_day,
        "characters": [
            {
                "character_id": b.character_id,
                "position": b.position_in_scene,
                "pose": b.pose,
                "action": b.physical_action,
                "wardrobe_anchor": b.wardrobe_anchor,
            }
            for b in shot.character_blocking
        ],
        "props": [
            {
                "prop_id": p.prop_id,
                "spatial_location": p.spatial_location,
                "state": p.state,
                "interaction_mode": p.interaction_mode,
            }
            for p in shot.prop_placements
        ],
        "spatial_relationships": [
            f"{r.subject_id} {r.relation} {r.object_id} [{r.coordinate_frame}]"
            for r in shot.spatial_relationships
        ],
        "camera": f"{shot.camera.shot_size}, {shot.camera.camera_angle}",
    }


def _build_chunk_user_prompt(
    *,
    snapshot: StoryBibleSnapshot,
    draft: EpisodeScriptDraft,
    package: ProductionPackageV2,
    chunk_beats: Sequence[ScriptBeat],
    scenes_by_index: Mapping[int, SceneDirectiveV2],
    prop_ledgers_by_scene: Mapping[int, Mapping[str, PropStateSnapshot]],
    env_entities_by_scene: Mapping[int, frozenset[str]],
    required_relations_by_scene: Mapping[int, Sequence[SpatialRelationship]],
    accepted_previous_shots: Sequence[ShotPlan],
) -> str:
    """Build a compact, authoritative user prompt for a 1-2 beat VisualDirector chunk."""
    vc = package.visual_continuity or snapshot.visual_continuity
    chunk_chars = sorted(
        {
            cname
            for b in chunk_beats
            for cname in (
                *b.characters_present,
                *(
                    (b.speaker,)
                    if b.speaker.strip().upper() != "NARRATOR"
                    and b.speaker.strip() in snapshot.characters
                    else ()
                ),
            )
        }
    )

    char_profiles: list[dict[str, Any]] = []
    for cname in chunk_chars:
        profile = snapshot.characters.get(cname)
        sig = ""
        if vc is not None and cname in vc.character_visual_signatures:
            sig = vc.character_visual_signatures[cname]
        elif profile is not None:
            sig = profile.visual_signature
        char_profiles.append(
            {
                "character_id": cname,
                "role": profile.role.value if profile is not None else "SUPPORTING",
                "visual_signature": sig,
            }
        )

    bible_summary: dict[str, Any] | None = None
    if vc is not None:
        bible_summary = {
            "primary_location_id": vc.primary_location_id,
            "primary_location_description": vc.primary_location_description,
            "environment_type": vc.environment_type,
            "time_of_day": vc.time_of_day,
            "lighting_palette": vc.lighting_palette,
            "lighting_source": vc.lighting_source,
            "color_grade": vc.color_grade,
            "cinematic_style_anchor": vc.cinematic_style_anchor,
            "recurring_environment_details": list(vc.recurring_environment_details),
            "forbidden_visual_elements": list(vc.forbidden_visual_elements),
            "reference_asset_ids": list(vc.reference_asset_ids),
        }

    beats_payload: list[dict[str, Any]] = []
    for beat in chunk_beats:
        directive = scenes_by_index[beat.scene_index]
        cont = directive.continuity
        shot_id = build_deterministic_shot_id(
            series_slug=snapshot.series_slug,
            episode_number=draft.episode_number,
            scene_index=beat.scene_index,
        )
        beat_id = build_script_beat_id(
            episode_number=draft.episode_number,
            scene_index=beat.scene_index,
        )
        scene_props = [
            p.model_dump(mode="json") for p in prop_ledgers_by_scene[beat.scene_index].values()
        ]
        req_rels = [
            r.model_dump(mode="json") for r in required_relations_by_scene.get(beat.scene_index, ())
        ]
        eff_env = beat.environment_type or (cont.environment_type if cont else "")
        eff_lighting = beat.lighting_override or (cont.lighting_override if cont else "")
        eff_transition = beat.transition_reason or (cont.transition_reason if cont else "")
        beats_payload.append(
            {
                "required_shot_id": shot_id,
                "required_script_beat_id": beat_id,
                "episode_number": draft.episode_number,
                "scene_index": beat.scene_index,
                "narration_text": beat.narration_text,
                "narrative_function": beat.narrative_function,
                "action": beat.action,
                "information_revealed": beat.information_revealed,
                "obstacle_or_conflict": beat.obstacle_or_conflict,
                "cause_from_previous_beat": beat.cause_from_previous_beat,
                "consequence": beat.consequence,
                "characters_present": list(beat.characters_present),
                "location_id": beat.location_id or (cont.location_id if cont else ""),
                "location_description": (
                    beat.location_description or (cont.location_description if cont else "")
                ),
                "environment_type": eff_env,
                "time_of_day": beat.time_of_day or (cont.time_of_day if cont else ""),
                "lighting_override": eff_lighting,
                "transition_reason": eff_transition,
                "prop_changes": [pc.model_dump(mode="json") for pc in beat.prop_changes],
                "active_props_in_scene": scene_props,
                "allowed_environment_entities": sorted(env_entities_by_scene[beat.scene_index]),
                "required_spatial_relationships": req_rels,
                "secondary_supporting_visual_prompt": beat.visual_prompt,
            }
        )

    payload: dict[str, Any] = {
        "series_title": snapshot.series_title,
        "tone_guide": snapshot.tone_guide,
        "episode_number": draft.episode_number,
        "protagonist_goal": draft.protagonist_goal,
        "personal_stakes": draft.personal_stakes,
        "visual_continuity_bible": bible_summary,
        "characters_in_chunk": char_profiles,
        "preceding_approved_shots": [
            _compact_previous_shot_summary(s) for s in accepted_previous_shots[-2:]
        ],
        "target_beats": beats_payload,
    }
    return (
        "Direct the exact ShotPlanBatch for the target_beats below.\n"
        "Use ONLY the exact required_shot_id, required_script_beat_id, episode_number, "
        "and scene_index values.\n"
        + json.dumps(payload, sort_keys=True, ensure_ascii=True)
    )


def _build_corrective_prompt(
    *,
    base_prompt: str,
    previous_batch: ShotPlanBatch,
    error_lines: Sequence[str],
) -> str:
    return (
        "Your previous ShotPlanBatch failed deterministic spatial/continuity contract validation.\n"
        "Fix EVERY violation below without inventing entities or altering scene_index ordering:\n"
        + "\n".join(f"- {line}" for line in error_lines)
        + "\n\nPrevious invalid ShotPlanBatch JSON:\n"
        + previous_batch.model_dump_json()
        + "\n\nOriginal chunk brief:\n"
        + base_prompt
        + "\n\nReturn ONLY the corrected ShotPlanBatch JSON."
    )


class VisualDirector:
    """Content Plane service generating deterministically validated, approved ShotPlanBatches."""

    def __init__(
        self,
        *,
        llm: StructuredLLMGeneratorPort,
        max_shots_per_chunk: int = MAX_SHOTS_PER_CHUNK,
        max_semantic_repairs: int = MAX_SEMANTIC_REPAIR_ATTEMPTS,
        max_schema_repairs: int = MAX_SCHEMA_REPAIR_ATTEMPTS,
    ) -> None:
        if max_shots_per_chunk < 1 or max_shots_per_chunk > MAX_SHOTS_PER_CHUNK:
            msg = (
                f"max_shots_per_chunk must be in 1..{MAX_SHOTS_PER_CHUNK}, "
                f"got {max_shots_per_chunk}."
            )
            raise ValueError(msg)
        if max_semantic_repairs < 0 or max_semantic_repairs > 2:
            msg = f"max_semantic_repairs must be in 0..2, got {max_semantic_repairs}."
            raise ValueError(msg)
        if max_schema_repairs < 0 or max_schema_repairs > 2:
            msg = f"max_schema_repairs must be in 0..2, got {max_schema_repairs}."
            raise ValueError(msg)
        self._llm = llm
        self._max_shots_per_chunk = max_shots_per_chunk
        self._max_semantic_repairs = max_semantic_repairs
        self._max_schema_repairs = max_schema_repairs

    def _normalize_chunk_shots(
        self,
        *,
        raw_batch: ShotPlanBatch,
        series_slug: str,
        episode_number: int,
        chunk_beats: Sequence[ScriptBeat],
    ) -> tuple[list[ShotPlan] | None, list[str]]:
        """Enforce exact 1-to-1 scene coverage and stamp deterministic shot/beat IDs."""
        errors: list[str] = []
        expected_indices = [b.scene_index for b in chunk_beats]
        if raw_batch.episode_number != episode_number:
            errors.append(
                f"[EPISODE_NUMBER_MISMATCH] batch episode_number={raw_batch.episode_number}, "
                f"expected {episode_number}."
            )

        ordered_shots = sorted(raw_batch.shots, key=lambda s: s.scene_index)
        actual_indices = [s.scene_index for s in ordered_shots]
        if actual_indices != expected_indices:
            errors.append(
                f"[SCENE_COVERAGE_MISMATCH] returned scene_index list {actual_indices} does not "
                f"match expected {expected_indices}."
            )
            return None, errors

        if errors:
            return None, errors

        normalized: list[ShotPlan] = []
        for beat, shot in zip(chunk_beats, ordered_shots, strict=True):
            raw_dict = shot.model_dump(mode="python")
            raw_dict["shot_id"] = build_deterministic_shot_id(
                series_slug=series_slug,
                episode_number=episode_number,
                scene_index=beat.scene_index,
                plan_version=1,
            )
            raw_dict["episode_number"] = episode_number
            raw_dict["scene_index"] = beat.scene_index
            raw_dict["plan_version"] = 1
            raw_dict["script_beat_id"] = build_script_beat_id(
                episode_number=episode_number,
                scene_index=beat.scene_index,
            )
            normalized.append(ShotPlan.model_validate(raw_dict))
        return normalized, []

    def _build_validation_context(
        self,
        *,
        snapshot: StoryBibleSnapshot,
        draft: EpisodeScriptDraft,
        package: ProductionPackageV2,
        beat: ScriptBeat,
        active_props: Mapping[str, PropStateSnapshot],
        known_environment_entities: frozenset[str],
        required_spatial_relationships: Sequence[SpatialRelationship],
        previous_shot: ShotPlan | None,
    ) -> ShotValidationContext:
        vc = package.visual_continuity or snapshot.visual_continuity
        merged_signatures = {c.name: c.visual_signature for c in snapshot.characters.values()}
        if vc is not None:
            merged_signatures.update(vc.character_visual_signatures)

        required_props: set[str] = {pc.prop_id for pc in beat.prop_changes}
        for init_prop in draft.initial_props:
            if init_prop.introduced_scene_index == beat.scene_index:
                required_props.add(init_prop.prop_id)

        action_driven = bool(
            beat.action.strip()
            or beat.prop_changes
            or beat.narrative_function in _ACTION_NARRATIVE_FUNCTIONS
        )

        return ShotValidationContext(
            known_character_ids=frozenset(snapshot.characters.keys()),
            required_character_ids=frozenset(beat.characters_present),
            character_visual_signatures=merged_signatures,
            active_props=dict(active_props),
            required_prop_ids=frozenset(required_props),
            known_environment_entities=known_environment_entities,
            required_spatial_relationships=tuple(required_spatial_relationships),
            previous_shot=previous_shot,
            visual_continuity=vc,
            action_driven_shot=action_driven,
        )

    def direct_episode(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        profile_name: str,
        snapshot: StoryBibleSnapshot,
        draft: EpisodeScriptDraft,
        package: ProductionPackageV2,
        required_spatial_relationships_by_scene: Mapping[int, Sequence[SpatialRelationship]]
        | None = None,
        extra_environment_entities: Collection[str] = (),
        use_cache: bool = True,
    ) -> VisualDirectorResult:
        """Generate, deterministically validate, and approve ShotPlans for every episode beat."""
        ordered_beats = sorted(draft.beats, key=lambda b: b.scene_index)
        scenes_by_index: dict[int, SceneDirectiveV2] = {s.scene_index: s for s in package.scenes}
        expected_indices = [b.scene_index for b in ordered_beats]
        if sorted(scenes_by_index.keys()) != expected_indices:
            msg = (
                "EpisodeScriptDraft beats and ProductionPackageV2 scenes must have identical "
                f"scene_index sets ({expected_indices} != {sorted(scenes_by_index.keys())})."
            )
            raise ValidationGateError(msg)

        vc = package.visual_continuity or snapshot.visual_continuity
        prop_ledgers_by_scene = _evolve_prop_ledgers_by_scene(draft, scenes_by_index)
        env_entities_by_scene = {
            b.scene_index: _collect_authoritative_environment_entities(
                beat=b,
                scene_directive=scenes_by_index[b.scene_index],
                visual_continuity=vc,
                extra_environment_entities=extra_environment_entities,
            )
            for b in ordered_beats
        }
        req_rels_map = required_spatial_relationships_by_scene or {}

        accepted_shots: list[ShotPlan] = []
        accepted_reports: list[SceneContractReport] = []
        accepted_approvals: list[ShotPlanApproval] = []

        total_in = 0
        total_out = 0
        total_ms = 0
        total_cost = _ZERO_USD
        chunks_executed = 0
        semantic_repairs_used = 0

        for start in range(0, len(ordered_beats), self._max_shots_per_chunk):
            chunk_beats = ordered_beats[start : start + self._max_shots_per_chunk]
            chunks_executed += 1

            base_prompt = _build_chunk_user_prompt(
                snapshot=snapshot,
                draft=draft,
                package=package,
                chunk_beats=chunk_beats,
                scenes_by_index=scenes_by_index,
                prop_ledgers_by_scene=prop_ledgers_by_scene,
                env_entities_by_scene=env_entities_by_scene,
                required_relations_by_scene=req_rels_map,
                accepted_previous_shots=accepted_shots,
            )
            current_prompt = base_prompt
            chunk_accepted = False
            last_error_lines: list[str] = []

            for attempt_idx in range(self._max_semantic_repairs + 1):
                gen = self._llm.generate_structured(
                    workspace_id=workspace_id,
                    production_run_id=production_run_id,
                    profile_name=profile_name,
                    response_model=ShotPlanBatch,
                    system_prompt=_VISUAL_DIRECTOR_SYSTEM_PROMPT,
                    user_prompt=current_prompt,
                    max_repair_attempts=self._max_schema_repairs,
                    use_cache=use_cache and attempt_idx == 0,
                )
                total_in += gen.total_input_tokens
                total_out += gen.total_output_tokens
                total_ms += gen.total_latency_ms
                total_cost += gen.total_cost_usd

                normalized_shots, struct_errors = self._normalize_chunk_shots(
                    raw_batch=gen.parsed,
                    series_slug=snapshot.series_slug,
                    episode_number=draft.episode_number,
                    chunk_beats=chunk_beats,
                )
                if normalized_shots is None:
                    last_error_lines = struct_errors
                    if attempt_idx < self._max_semantic_repairs:
                        semantic_repairs_used += 1
                        current_prompt = _build_corrective_prompt(
                            base_prompt=base_prompt,
                            previous_batch=gen.parsed,
                            error_lines=last_error_lines,
                        )
                        continue
                    msg = (
                        f"VisualDirector failed chunk structure validation for episode "
                        f"{draft.episode_number}: {'; '.join(last_error_lines)}"
                    )
                    raise ValidationGateError(
                        msg,
                        context={
                            "episode_number": draft.episode_number,
                            "scene_indices": [b.scene_index for b in chunk_beats],
                            "errors": last_error_lines,
                        },
                    )

                chunk_reports: list[SceneContractReport] = []
                invalid_lines: list[str] = []
                unresolved_reports: list[SceneContractReport] = []
                running_prev: ShotPlan | None = accepted_shots[-1] if accepted_shots else None

                for beat, shot in zip(chunk_beats, normalized_shots, strict=True):
                    ctx = self._build_validation_context(
                        snapshot=snapshot,
                        draft=draft,
                        package=package,
                        beat=beat,
                        active_props=prop_ledgers_by_scene[beat.scene_index],
                        known_environment_entities=env_entities_by_scene[beat.scene_index],
                        required_spatial_relationships=req_rels_map.get(beat.scene_index, ()),
                        previous_shot=running_prev,
                    )
                    report = validate_shot_plan(shot, ctx)
                    chunk_reports.append(report)

                    if report.status == "INVALID":
                        for v in report.violations:
                            if v.severity == "ERROR":
                                invalid_lines.append(
                                    f"scene={shot.scene_index} [{v.code}] ({v.field_path}): "
                                    f"{v.message} -> FIX: {v.corrective_suggestion}"
                                )
                    elif report.status == "UNRESOLVED":
                        unresolved_reports.append(report)
                    else:
                        running_prev = shot

                if unresolved_reports and not invalid_lines:
                    diag = [
                        f"scene_shot={r.shot_id} [{v.code}]: {v.message}"
                        for r in unresolved_reports
                        for v in r.violations
                    ]
                    msg = (
                        f"VisualDirector rejected UNRESOLVED ShotPlan(s) for episode "
                        f"{draft.episode_number} (fail-closed): {'; '.join(diag)}"
                    )
                    raise ValidationGateError(
                        msg,
                        context={
                            "episode_number": draft.episode_number,
                            "status": "UNRESOLVED",
                            "unresolved_shot_ids": [r.shot_id for r in unresolved_reports],
                            "diagnostics": diag,
                        },
                    )

                if invalid_lines:
                    last_error_lines = invalid_lines
                    if attempt_idx < self._max_semantic_repairs:
                        semantic_repairs_used += 1
                        current_prompt = _build_corrective_prompt(
                            base_prompt=base_prompt,
                            previous_batch=ShotPlanBatch(
                                episode_number=draft.episode_number,
                                shots=tuple(normalized_shots),
                            ),
                            error_lines=last_error_lines,
                        )
                        continue
                    msg = (
                        f"VisualDirector ShotPlan validation failed after bounded repair for "
                        f"episode {draft.episode_number}: {'; '.join(last_error_lines)}"
                    )
                    raise ValidationGateError(
                        msg,
                        context={
                            "episode_number": draft.episode_number,
                            "scene_indices": [b.scene_index for b in chunk_beats],
                            "status": "INVALID",
                            "errors": last_error_lines,
                        },
                    )

                for shot, report in zip(normalized_shots, chunk_reports, strict=True):
                    approval = build_shot_plan_approval(
                        shot_plan=shot,
                        report=report,
                        approved_by="visual_director_validator",
                    )
                    accepted_shots.append(shot)
                    accepted_reports.append(report)
                    accepted_approvals.append(approval)
                chunk_accepted = True
                break

            if not chunk_accepted:
                msg = (
                    f"VisualDirector did not produce an approved chunk for episode "
                    f"{draft.episode_number}."
                )
                raise ValidationGateError(msg)

        final_batch = ShotPlanBatch(
            episode_number=draft.episode_number,
            shots=tuple(accepted_shots),
        )
        with bind_log_context(
            workspace_id=workspace_id,
            production_run_id=production_run_id,
        ):
            logger.info(
                "visual_director_completed",
                episode_number=draft.episode_number,
                shot_count=len(final_batch.shots),
                chunks_executed=chunks_executed,
                semantic_repairs_used=semantic_repairs_used,
                total_input_tokens=total_in,
                total_output_tokens=total_out,
                total_latency_ms=total_ms,
                total_cost_usd=str(total_cost),
                batch_sha256=final_batch.canonical_sha256(),
            )
        return VisualDirectorResult(
            shot_plan_batch=final_batch,
            validation_reports=tuple(accepted_reports),
            approvals=tuple(accepted_approvals),
            total_input_tokens=total_in,
            total_output_tokens=total_out,
            total_latency_ms=total_ms,
            total_cost_usd=total_cost,
            chunks_executed=chunks_executed,
            semantic_repairs_used=semantic_repairs_used,
        )
