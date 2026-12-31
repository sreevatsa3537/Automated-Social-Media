"""Pure Python deterministic pre-generation Scene Contract Validator for ShotPlan contracts.

Architectural invariants:
- Pure Python only: zero LLM calls, zero HTTP requests, zero PostgreSQL queries.
- Lives in `media_platform.contracts` and imports ONLY from `media_platform.contracts.*`.
- Validates structured authoritative constraints (character blocking, prop ledger states,
  spatial relationship consistency, continuity locks, and narrative action representation).
- Reports uncertainty as `WARNING` / `UNRESOLVED` when authoritative context is incomplete,
  rather than inventing false contradictions from arbitrary English narration.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

from media_platform.contracts.production_package import (
    PropStateSnapshot,
    VisualContinuitySpec,
)
from media_platform.contracts.shot_plan import (
    CoordinateFrame,
    SceneContractReport,
    SceneContractStatus,
    SceneContractViolation,
    ShotPlan,
    SpatialRelationship,
    SpatialRelationType,
)

SCENE_CONTRACT_VALIDATOR_VERSION = "1.0.0"

# Pairs of relations that cannot simultaneously hold for the same (subject, object, frame).
_MUTUALLY_EXCLUSIVE_SAME_PAIR: frozenset[frozenset[SpatialRelationType]] = frozenset(
    {
        frozenset({"left_of", "right_of"}),
        frozenset({"above", "below"}),
        frozenset({"above", "beneath"}),
        frozenset({"on_top_of", "below"}),
        frozenset({"on_top_of", "beneath"}),
        frozenset({"behind", "in_front_of"}),
        frozenset({"inside", "outside"}),
    }
)

# Strict asymmetric relations: (A, r, B, frame) and (B, r, A, frame) cannot both hold.
_STRICT_ASYMMETRIC_RELATIONS: frozenset[SpatialRelationType] = frozenset(
    {
        "left_of",
        "right_of",
        "above",
        "below",
        "beneath",
        "behind",
        "in_front_of",
        "inside",
        "on_top_of",
    }
)

# Swapped-pair contradictions: (A, r1, B) contradicts (B, r2, A) in the same frame.
_SWAPPED_INCOMPATIBLE_PAIRS: frozenset[tuple[SpatialRelationType, SpatialRelationType]] = frozenset(
    {
        ("inside", "outside"),
        ("outside", "inside"),
    }
)

# Relations expressing physical surface/support placement (subject cannot be on_top_of X and
# simultaneously beneath Y when one placement is mandatory).
_EXCLUSIVE_PLACEMENT_RELATIONS: frozenset[SpatialRelationType] = frozenset(
    {"beneath", "below", "above", "on_top_of", "inside"}
)

_ACTION_SPATIAL_RELATIONS: frozenset[SpatialRelationType] = frozenset(
    {"reaching_towards", "holding", "touching"}
)

_STATIC_PASSIVE_ACTIONS: frozenset[str] = frozenset(
    {
        "standing",
        "standing still",
        "posing",
        "posing for camera",
        "static portrait",
        "smiling at camera",
        "idle",
        "waiting",
        "none",
    }
)

_COLOR_TOKENS: frozenset[str] = frozenset(
    {
        "black",
        "white",
        "red",
        "crimson",
        "blue",
        "navy",
        "green",
        "yellow",
        "gold",
        "silver",
        "gray",
        "grey",
        "charcoal",
        "slate",
        "brown",
        "tan",
        "beige",
        "orange",
        "purple",
        "pink",
    }
)

_WARDROBE_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "the",
        "in",
        "on",
        "with",
        "wearing",
        "dressed",
        "carrying",
        "holding",
        "man",
        "woman",
        "person",
        "character",
        "tall",
        "short",
        "young",
        "old",
    }
)

_NIGHT_CONTRADICTORY_LIGHTING_RE = re.compile(
    r"\b(?:bright\s+daylight|midday\s+sun|sunny\s+afternoon|broad\s+daylight|"
    r"direct\s+sunlight|bright\s+sunshine|blue\s+daytime\s+sky)\b",
    re.IGNORECASE,
)
_DAY_CONTRADICTORY_LIGHTING_RE = re.compile(
    r"\b(?:pitch\s+black\s+midnight|midnight\s+darkness|total\s+nighttime\s+darkness)\b",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[a-z0-9]+")


def _norm(value: str) -> str:
    return " ".join(value.strip().lower().split())


def _extract_tokens(text: str) -> set[str]:
    return {t for t in _WORD_RE.findall(text.lower()) if len(t) >= 3}


def _wardrobe_conflicts_with_signature(wardrobe_anchor: str, signature: str) -> bool:
    """Detect explicit wardrobe contradictions against an authoritative character signature."""
    w_tokens = _extract_tokens(wardrobe_anchor) - _WARDROBE_STOPWORDS
    s_tokens = _extract_tokens(signature) - _WARDROBE_STOPWORDS
    if not w_tokens or not s_tokens:
        return False

    w_colors = w_tokens.intersection(_COLOR_TOKENS)
    s_colors = s_tokens.intersection(_COLOR_TOKENS)
    if w_colors and s_colors and w_colors.isdisjoint(s_colors):
        return True

    return w_tokens.isdisjoint(s_tokens)


class ShotValidationContext(BaseModel):
    """Authoritative story, prop, spatial, and continuity context for validating a ShotPlan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    known_character_ids: frozenset[str] = Field(default_factory=frozenset)
    required_character_ids: frozenset[str] = Field(default_factory=frozenset)
    character_visual_signatures: dict[str, str] = Field(default_factory=dict)
    active_props: dict[str, PropStateSnapshot] = Field(default_factory=dict)
    required_prop_ids: frozenset[str] = Field(default_factory=frozenset)
    known_environment_entities: frozenset[str] = Field(default_factory=frozenset)
    required_spatial_relationships: tuple[SpatialRelationship, ...] = Field(default_factory=tuple)
    previous_shot: ShotPlan | None = None
    visual_continuity: VisualContinuitySpec | None = None
    action_driven_shot: bool = False


def _validate_characters(
    shot_plan: ShotPlan,
    context: ShotValidationContext,
    violations: list[SceneContractViolation],
) -> set[str]:
    known_chars_norm = {_norm(c): c for c in context.known_character_ids}
    sig_by_norm = {_norm(k): v for k, v in context.character_visual_signatures.items()}
    placed_chars_norm: set[str] = set()

    if not known_chars_norm and shot_plan.character_blocking:
        violations.append(
            SceneContractViolation(
                code="CHARACTER_REGISTRY_UNSPECIFIED",
                severity="WARNING",
                field_path="character_blocking",
                message=(
                    "Validation context omitted known_character_ids; character identity "
                    "membership could not be fully verified."
                ),
                evidence=f"characters={[b.character_id for b in shot_plan.character_blocking]}",
                corrective_suggestion=(
                    "Provide known_character_ids in ShotValidationContext for strict checks."
                ),
            )
        )

    for idx, blk in enumerate(shot_plan.character_blocking):
        c_norm = _norm(blk.character_id)
        placed_chars_norm.add(c_norm)
        if known_chars_norm and c_norm not in known_chars_norm:
            violations.append(
                SceneContractViolation(
                    code="UNKNOWN_CHARACTER_ID",
                    severity="ERROR",
                    field_path=f"character_blocking[{idx}].character_id",
                    message=(
                        f"Shot '{shot_plan.shot_id}' references unknown character "
                        f"'{blk.character_id}'."
                    ),
                    evidence=f"known={sorted(context.known_character_ids)}",
                    corrective_suggestion=(
                        "Use only canonical character IDs defined in the Story Bible."
                    ),
                )
            )
        if (
            blk.wardrobe_anchor.strip()
            and c_norm in sig_by_norm
            and not shot_plan.continuity.transition_reason.strip()
            and _wardrobe_conflicts_with_signature(blk.wardrobe_anchor, sig_by_norm[c_norm])
        ):
            violations.append(
                SceneContractViolation(
                    code="WARDROBE_SIGNATURE_CONFLICT",
                    severity="ERROR",
                    field_path=f"character_blocking[{idx}].wardrobe_anchor",
                    message=(
                        f"Character '{blk.character_id}' wardrobe_anchor "
                        f"'{blk.wardrobe_anchor}' contradicts canonical visual signature."
                    ),
                    evidence=f"signature='{sig_by_norm[c_norm]}'",
                    corrective_suggestion=(
                        "Align wardrobe_anchor with the character's Story Bible signature or "
                        "declare an explicit continuity.transition_reason."
                    ),
                )
            )

    for req_char in sorted(context.required_character_ids):
        if _norm(req_char) not in placed_chars_norm:
            violations.append(
                SceneContractViolation(
                    code="MISSING_REQUIRED_CHARACTER",
                    severity="ERROR",
                    field_path="character_blocking",
                    message=(
                        f"Required character '{req_char}' is missing from shot "
                        f"'{shot_plan.shot_id}'."
                    ),
                    evidence=f"placed={sorted(placed_chars_norm)}",
                    corrective_suggestion=f"Add CharacterBlocking for '{req_char}'.",
                )
            )

    for idx, blk in enumerate(shot_plan.character_blocking):
        for other in blk.interacting_with_characters:
            if _norm(other) not in placed_chars_norm:
                violations.append(
                    SceneContractViolation(
                        code="NONEXISTENT_INTERACTING_CHARACTER",
                        severity="ERROR",
                        field_path=f"character_blocking[{idx}].interacting_with_characters",
                        message=(
                            f"Character '{blk.character_id}' interacts with absent character "
                            f"'{other}'."
                        ),
                        evidence=f"placed={sorted(placed_chars_norm)}",
                        corrective_suggestion=(
                            f"Add '{other}' to character_blocking or remove the interaction."
                        ),
                    )
                )

    return placed_chars_norm


def _validate_props(
    shot_plan: ShotPlan,
    context: ShotValidationContext,
    violations: list[SceneContractViolation],
) -> set[str]:
    active_by_id = {pid.strip().lower(): snap for pid, snap in context.active_props.items()}
    placed_props: set[str] = set()

    if not active_by_id and shot_plan.prop_placements:
        violations.append(
            SceneContractViolation(
                code="PROP_LEDGER_UNSPECIFIED",
                severity="WARNING",
                field_path="prop_placements",
                message=(
                    "Validation context omitted active_props; prop existence and state could "
                    "not be verified against the prop ledger."
                ),
                evidence=f"props={[p.prop_id for p in shot_plan.prop_placements]}",
                corrective_suggestion=(
                    "Provide active_props in ShotValidationContext for strict prop validation."
                ),
            )
        )

    for idx, prop in enumerate(shot_plan.prop_placements):
        pid = prop.prop_id.strip().lower()
        placed_props.add(pid)
        if active_by_id:
            if pid not in active_by_id:
                violations.append(
                    SceneContractViolation(
                        code="UNKNOWN_PROP_ID",
                        severity="ERROR",
                        field_path=f"prop_placements[{idx}].prop_id",
                        message=(
                            f"Shot '{shot_plan.shot_id}' places unintroduced prop '{prop.prop_id}'."
                        ),
                        evidence=f"active_props={sorted(active_by_id)}",
                        corrective_suggestion=(
                            "Use only tracked props declared in the active prop ledger."
                        ),
                    )
                )
            else:
                expected_state = active_by_id[pid].state
                if _norm(prop.state) != _norm(expected_state):
                    violations.append(
                        SceneContractViolation(
                            code="PROP_STATE_MISMATCH",
                            severity="ERROR",
                            field_path=f"prop_placements[{idx}].state",
                            message=(
                                f"Prop '{prop.prop_id}' state '{prop.state}' contradicts "
                                f"active prop ledger state '{expected_state}'."
                            ),
                            evidence=f"expected='{expected_state}', actual='{prop.state}'",
                            corrective_suggestion=(
                                f"Set prop '{prop.prop_id}' state to '{expected_state}'."
                            ),
                        )
                    )

    for req_pid in sorted(context.required_prop_ids):
        if req_pid.strip().lower() not in placed_props:
            violations.append(
                SceneContractViolation(
                    code="MISSING_REQUIRED_PROP",
                    severity="ERROR",
                    field_path="prop_placements",
                    message=(
                        f"Required active prop '{req_pid}' is missing from shot "
                        f"'{shot_plan.shot_id}'."
                    ),
                    evidence=f"placed_props={sorted(placed_props)}",
                    corrective_suggestion=f"Add PropPlacement for '{req_pid}'.",
                )
            )

    for idx, blk in enumerate(shot_plan.character_blocking):
        for target_prop in blk.interacting_with_props:
            if target_prop.strip().lower() not in placed_props:
                violations.append(
                    SceneContractViolation(
                        code="ABSENT_INTERACTING_PROP",
                        severity="ERROR",
                        field_path=f"character_blocking[{idx}].interacting_with_props",
                        message=(
                            f"Character '{blk.character_id}' interacts with prop '{target_prop}' "
                            "which is absent from prop_placements."
                        ),
                        evidence=f"placed_props={sorted(placed_props)}",
                        corrective_suggestion=(
                            f"Place '{target_prop}' in prop_placements or remove interaction."
                        ),
                    )
                )

    return placed_props


def _validate_spatial_relationships(
    shot_plan: ShotPlan,
    context: ShotValidationContext,
    *,
    placed_chars_norm: set[str],
    placed_props_norm: set[str],
    violations: list[SceneContractViolation],
) -> None:
    known_chars_norm = {_norm(c) for c in context.known_character_ids}
    known_props_norm = {p.strip().lower() for p in context.active_props}
    known_env_norm = {_norm(e) for e in context.known_environment_entities}
    env_specified = bool(known_env_norm)

    allowed_locations = {_norm(shot_plan.continuity.location_id)}
    if context.visual_continuity is not None:
        allowed_locations.add(_norm(context.visual_continuity.primary_location_id))

    placed_entities = placed_chars_norm | placed_props_norm
    valid_entities = placed_entities | known_env_norm | allowed_locations

    seen_exact: set[tuple[str, SpatialRelationType, str, CoordinateFrame]] = set()
    pair_relations: dict[tuple[str, str, CoordinateFrame], set[SpatialRelationType]] = {}

    for idx, rel in enumerate(shot_plan.spatial_relationships):
        subj = _norm(rel.subject_id)
        obj = _norm(rel.object_id)

        for role, ent_raw, ent_norm in (
            ("subject_id", rel.subject_id, subj),
            ("object_id", rel.object_id, obj),
        ):
            if ent_norm in valid_entities:
                continue
            if ent_norm in known_chars_norm or ent_norm in known_props_norm:
                violations.append(
                    SceneContractViolation(
                        code="SPATIAL_ENTITY_NOT_IN_SHOT",
                        severity="ERROR",
                        field_path=f"spatial_relationships[{idx}].{role}",
                        message=(
                            f"Spatial relationship references known entity '{ent_raw}' which "
                            "is not placed in this shot."
                        ),
                        evidence=f"relation=({rel.subject_id}, {rel.relation}, {rel.object_id})",
                        corrective_suggestion=(
                            f"Add '{ent_raw}' to character_blocking/prop_placements or remove "
                            "the spatial relationship."
                        ),
                    )
                )
            elif env_specified:
                violations.append(
                    SceneContractViolation(
                        code="UNKNOWN_SPATIAL_ENTITY",
                        severity="ERROR",
                        field_path=f"spatial_relationships[{idx}].{role}",
                        message=(
                            f"Spatial relationship references unknown entity '{ent_raw}' not "
                            "in shot characters, props, or known_environment_entities."
                        ),
                        evidence=f"known_env={sorted(context.known_environment_entities)}",
                        corrective_suggestion=(
                            f"Use an established character, prop, or environment landmark "
                            f"instead of '{ent_raw}'."
                        ),
                    )
                )
            else:
                violations.append(
                    SceneContractViolation(
                        code="UNVERIFIED_ENVIRONMENT_ENTITY",
                        severity="WARNING",
                        field_path=f"spatial_relationships[{idx}].{role}",
                        message=(
                            f"Spatial relationship references environment entity '{ent_raw}', "
                            "but known_environment_entities was not provided in context."
                        ),
                        evidence=f"relation=({rel.subject_id}, {rel.relation}, {rel.object_id})",
                        corrective_suggestion=(
                            "Provide known_environment_entities in ShotValidationContext to "
                            "verify environment landmarks."
                        ),
                    )
                )

        exact_key = (subj, rel.relation, obj, rel.coordinate_frame)
        if exact_key in seen_exact:
            violations.append(
                SceneContractViolation(
                    code="DUPLICATE_SPATIAL_RELATION",
                    severity="ERROR",
                    field_path=f"spatial_relationships[{idx}]",
                    message=(
                        f"Duplicate spatial relationship ({rel.subject_id}, {rel.relation}, "
                        f"{rel.object_id}) in frame {rel.coordinate_frame}."
                    ),
                    evidence=str(exact_key),
                    corrective_suggestion="Remove the duplicate SpatialRelationship entry.",
                )
            )
        else:
            seen_exact.add(exact_key)

        same_pair = pair_relations.setdefault((subj, obj, rel.coordinate_frame), set())
        for existing_rel in same_pair:
            if frozenset({existing_rel, rel.relation}) in _MUTUALLY_EXCLUSIVE_SAME_PAIR:
                violations.append(
                    SceneContractViolation(
                        code="CONTRADICTORY_SPATIAL_RELATION",
                        severity="ERROR",
                        field_path=f"spatial_relationships[{idx}]",
                        message=(
                            f"Contradictory spatial relationships for "
                            f"({rel.subject_id}, {rel.object_id}) in frame "
                            f"{rel.coordinate_frame}: '{existing_rel}' vs '{rel.relation}'."
                        ),
                        evidence=f"pair=({rel.subject_id}, {rel.object_id})",
                        corrective_suggestion=(
                            f"Resolve the contradiction between '{existing_rel}' and "
                            f"'{rel.relation}'."
                        ),
                    )
                )
        same_pair.add(rel.relation)

        reverse_rels = pair_relations.get((obj, subj, rel.coordinate_frame), set())
        if rel.relation in _STRICT_ASYMMETRIC_RELATIONS and rel.relation in reverse_rels:
            violations.append(
                SceneContractViolation(
                    code="CONTRADICTORY_SPATIAL_RELATION",
                    severity="ERROR",
                    field_path=f"spatial_relationships[{idx}]",
                    message=(
                        f"Symmetric contradiction for asymmetric relation '{rel.relation}' "
                        f"between '{rel.subject_id}' and '{rel.object_id}'."
                    ),
                    evidence=f"frame={rel.coordinate_frame}",
                    corrective_suggestion=(
                        f"Keep only one direction for asymmetric relation '{rel.relation}'."
                    ),
                )
            )
        for rev_rel in reverse_rels:
            if (rel.relation, rev_rel) in _SWAPPED_INCOMPATIBLE_PAIRS:
                violations.append(
                    SceneContractViolation(
                        code="CONTRADICTORY_SPATIAL_RELATION",
                        severity="ERROR",
                        field_path=f"spatial_relationships[{idx}]",
                        message=(
                            f"Incompatible swapped spatial relations between "
                            f"'{rel.subject_id}' and '{rel.object_id}': "
                            f"'{rel.relation}' vs '{rev_rel}'."
                        ),
                        evidence=f"frame={rel.coordinate_frame}",
                        corrective_suggestion="Remove the contradictory spatial relation.",
                    )
                )

    # Verify all mandatory spatial relationships from context are represented and not contradicted
    for req in context.required_spatial_relationships:
        if not req.mandatory:
            continue
        req_subj = _norm(req.subject_id)
        req_obj = _norm(req.object_id)
        req_key = (req_subj, req.relation, req_obj, req.coordinate_frame)

        # Check for conflicting placement of the same subject onto a different object/relation
        for actual in shot_plan.spatial_relationships:
            if _norm(actual.subject_id) != req_subj:
                continue
            if actual.coordinate_frame != req.coordinate_frame:
                continue
            act_obj = _norm(actual.object_id)
            if (
                req.relation in _EXCLUSIVE_PLACEMENT_RELATIONS
                and actual.relation in _EXCLUSIVE_PLACEMENT_RELATIONS
                and (actual.relation != req.relation or act_obj != req_obj)
            ):
                violations.append(
                    SceneContractViolation(
                        code="CONFLICTING_MANDATORY_SPATIAL_RELATION",
                        severity="ERROR",
                        field_path="spatial_relationships",
                        message=(
                            f"Shot places '{actual.subject_id}' as "
                            f"'{actual.relation} {actual.object_id}', conflicting with mandatory "
                            f"placement '{req.relation} {req.object_id}'."
                        ),
                        evidence=(
                            f"required=({req.subject_id}, {req.relation}, {req.object_id}); "
                            f"actual=({actual.subject_id}, {actual.relation}, {actual.object_id})"
                        ),
                        corrective_suggestion=(
                            f"Place '{req.subject_id}' strictly '{req.relation} {req.object_id}'."
                        ),
                    )
                )

        if req_key not in seen_exact:
            violations.append(
                SceneContractViolation(
                    code="MISSING_REQUIRED_SPATIAL_RELATION",
                    severity="ERROR",
                    field_path="spatial_relationships",
                    message=(
                        f"Missing mandatory spatial relationship: "
                        f"({req.subject_id}, {req.relation}, {req.object_id}) "
                        f"[{req.coordinate_frame}]."
                    ),
                    evidence=f"provenance={req.provenance}",
                    corrective_suggestion=(
                        f"Add SpatialRelationship({req.subject_id} {req.relation} {req.object_id}) "
                        "to the ShotPlan."
                    ),
                )
            )


def _validate_environment_and_continuity(
    shot_plan: ShotPlan,
    context: ShotValidationContext,
    violations: list[SceneContractViolation],
) -> None:
    has_transition = bool(shot_plan.continuity.transition_reason.strip())

    baseline_loc: str | None = None
    baseline_env: str | None = None
    baseline_time: str | None = None

    if context.previous_shot is not None:
        baseline_loc = context.previous_shot.continuity.location_id
        baseline_env = context.previous_shot.continuity.environment_type
        baseline_time = context.previous_shot.continuity.time_of_day
    elif context.visual_continuity is not None:
        baseline_loc = context.visual_continuity.primary_location_id
        baseline_env = context.visual_continuity.environment_type
        baseline_time = context.visual_continuity.time_of_day
    else:
        violations.append(
            SceneContractViolation(
                code="CONTINUITY_BASELINE_UNSPECIFIED",
                severity="WARNING",
                field_path="continuity",
                message=(
                    "Neither previous_shot nor visual_continuity was supplied; location, "
                    "environment, and time-of-day continuity could not be verified."
                ),
                evidence=f"location_id={shot_plan.continuity.location_id}",
                corrective_suggestion=(
                    "Pass visual_continuity or previous_shot in ShotValidationContext."
                ),
            )
        )

    if baseline_loc is not None and _norm(shot_plan.continuity.location_id) != _norm(baseline_loc):
        if not has_transition:
            violations.append(
                SceneContractViolation(
                    code="UNEXPLAINED_LOCATION_CHANGE",
                    severity="ERROR",
                    field_path="continuity.location_id",
                    message=(
                        f"Shot changes location_id from '{baseline_loc}' to "
                        f"'{shot_plan.continuity.location_id}' without transition_reason."
                    ),
                    evidence=f"baseline='{baseline_loc}', actual='{shot_plan.continuity.location_id}'",
                    corrective_suggestion=(
                        f"Keep location_id='{baseline_loc}' or provide continuity.transition_reason."
                    ),
                )
            )

    if baseline_env is not None and shot_plan.continuity.environment_type != baseline_env:
        if not has_transition:
            violations.append(
                SceneContractViolation(
                    code="UNEXPLAINED_ENVIRONMENT_CHANGE",
                    severity="ERROR",
                    field_path="continuity.environment_type",
                    message=(
                        f"Shot changes environment_type from '{baseline_env}' to "
                        f"'{shot_plan.continuity.environment_type}' without transition_reason."
                    ),
                    evidence=(
                        f"baseline='{baseline_env}', "
                        f"actual='{shot_plan.continuity.environment_type}'"
                    ),
                    corrective_suggestion=(
                        f"Keep environment_type='{baseline_env}' or provide transition_reason."
                    ),
                )
            )

    if baseline_time is not None and shot_plan.continuity.time_of_day != baseline_time:
        if not has_transition:
            violations.append(
                SceneContractViolation(
                    code="UNEXPLAINED_TIME_CHANGE",
                    severity="ERROR",
                    field_path="continuity.time_of_day",
                    message=(
                        f"Shot changes time_of_day from '{baseline_time}' to "
                        f"'{shot_plan.continuity.time_of_day}' without transition_reason."
                    ),
                    evidence=(
                        f"baseline='{baseline_time}', actual='{shot_plan.continuity.time_of_day}'"
                    ),
                    corrective_suggestion=(
                        f"Keep time_of_day='{baseline_time}' or provide transition_reason."
                    ),
                )
            )

    lighting_text = shot_plan.constraints.lighting_requirements
    if lighting_text.strip() and not has_transition:
        if shot_plan.continuity.time_of_day == "night" and _NIGHT_CONTRADICTORY_LIGHTING_RE.search(
            lighting_text
        ):
            violations.append(
                SceneContractViolation(
                    code="LIGHTING_CONTINUITY_CONFLICT",
                    severity="ERROR",
                    field_path="constraints.lighting_requirements",
                    message=(
                        "Nighttime shot specifies daylight/sunlight lighting requirements "
                        "without a transition."
                    ),
                    evidence=f"lighting_requirements='{lighting_text[:160]}'",
                    corrective_suggestion=(
                        "Replace daylight lighting cues with consistent nocturnal lighting."
                    ),
                )
            )
        elif shot_plan.continuity.time_of_day == "day" and _DAY_CONTRADICTORY_LIGHTING_RE.search(
            lighting_text
        ):
            violations.append(
                SceneContractViolation(
                    code="LIGHTING_CONTINUITY_CONFLICT",
                    severity="ERROR",
                    field_path="constraints.lighting_requirements",
                    message=(
                        "Daytime shot specifies midnight/nighttime darkness lighting requirements "
                        "without a transition."
                    ),
                    evidence=f"lighting_requirements='{lighting_text[:160]}'",
                    corrective_suggestion=(
                        "Align lighting_requirements with the declared daytime setting."
                    ),
                )
            )

    if context.visual_continuity is not None and context.visual_continuity.forbidden_visual_elements:
        positive_text = " ".join(
            [
                shot_plan.environment_layout,
                shot_plan.constraints.lighting_requirements,
                shot_plan.constraints.environmental_requirements,
                *shot_plan.constraints.required_visible_details,
            ]
        ).lower()
        for forbidden in context.visual_continuity.forbidden_visual_elements:
            clean_forb = forbidden.strip().lower()
            if not clean_forb:
                continue
            pattern = re.compile(rf"\b{re.escape(clean_forb)}\b", re.IGNORECASE)
            if pattern.search(positive_text):
                violations.append(
                    SceneContractViolation(
                        code="FORBIDDEN_VISUAL_ELEMENT",
                        severity="ERROR",
                        field_path="constraints",
                        message=(
                            f"Shot plan includes visual element '{forbidden}' explicitly "
                            "forbidden by VisualContinuitySpec."
                        ),
                        evidence=f"forbidden='{forbidden}'",
                        corrective_suggestion=(
                            f"Remove '{forbidden}' from shot layout/constraints and keep it "
                            "in negative_constraints."
                        ),
                    )
                )


def _validate_narrative_representation(
    shot_plan: ShotPlan,
    context: ShotValidationContext,
    violations: list[SceneContractViolation],
) -> None:
    evidence_tokens = _extract_tokens(shot_plan.required_visual_evidence)
    if len(evidence_tokens) < 2:
        violations.append(
            SceneContractViolation(
                code="INSUFFICIENT_VISUAL_EVIDENCE",
                severity="ERROR",
                field_path="required_visual_evidence",
                message=(
                    "required_visual_evidence must describe concrete visible proof of the "
                    "narrated event (at least two meaningful words)."
                ),
                evidence=f"required_visual_evidence='{shot_plan.required_visual_evidence}'",
                corrective_suggestion=(
                    "Specify the exact visible action or object state proving the narration."
                ),
            )
        )

    requires_action = context.action_driven_shot or any(
        r.relation in _ACTION_SPATIAL_RELATIONS for r in context.required_spatial_relationships
    )
    if requires_action:
        has_active_char_action = any(
            _norm(b.physical_action) not in _STATIC_PASSIVE_ACTIONS
            for b in shot_plan.character_blocking
        )
        has_prop_interaction = any(
            p.interaction_mode != "untouched" for p in shot_plan.prop_placements
        )
        if not has_active_char_action and not has_prop_interaction:
            violations.append(
                SceneContractViolation(
                    code="STATIC_PORTRAIT_FOR_ACTION_SHOT",
                    severity="ERROR",
                    field_path="character_blocking",
                    message=(
                        "Action-driven shot lacks an active character physical_action or "
                        "non-untouched prop interaction (static portrait rejected)."
                    ),
                    evidence=(
                        f"actions={[b.physical_action for b in shot_plan.character_blocking]}"
                    ),
                    corrective_suggestion=(
                        "Specify a concrete physical_action and/or prop interaction_mode "
                        "representing the narrated event."
                    ),
                )
            )


def validate_shot_plan(
    shot_plan: ShotPlan,
    context: ShotValidationContext,
) -> SceneContractReport:
    """Deterministically validate an immutable `ShotPlan` against authoritative story context.

    Returns a `SceneContractReport`:
    - `status="INVALID"` when one or more `ERROR` violations are found.
    - `status="UNRESOLVED"` when zero `ERROR`s exist but `WARNING`s indicate missing context.
    - `status="VALID"` when all applicable checks pass cleanly.
    """
    violations: list[SceneContractViolation] = []

    placed_chars_norm = _validate_characters(shot_plan, context, violations)
    placed_props_norm = _validate_props(shot_plan, context, violations)
    _validate_spatial_relationships(
        shot_plan,
        context,
        placed_chars_norm=placed_chars_norm,
        placed_props_norm=placed_props_norm,
        violations=violations,
    )
    _validate_environment_and_continuity(shot_plan, context, violations)
    _validate_narrative_representation(shot_plan, context, violations)

    has_errors = any(v.severity == "ERROR" for v in violations)
    has_warnings = any(v.severity == "WARNING" for v in violations)
    status: SceneContractStatus = (
        "INVALID" if has_errors else ("UNRESOLVED" if has_warnings else "VALID")
    )
    suggestions = tuple(dict.fromkeys(v.corrective_suggestion for v in violations))

    return SceneContractReport(
        shot_id=shot_plan.shot_id,
        shot_plan_sha256=shot_plan.canonical_sha256(),
        status=status,
        violations=tuple(violations),
        corrective_suggestions=suggestions,
        validator_version=SCENE_CONTRACT_VALIDATOR_VERSION,
    )
