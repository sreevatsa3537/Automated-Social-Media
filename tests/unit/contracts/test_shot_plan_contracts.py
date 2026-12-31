"""Unit tests for PR #16 Commit 2A: ShotPlan contracts and deterministic spatial validation."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from media_platform.contracts import (
    CameraComposition,
    CharacterBlocking,
    PropPlacement,
    PropStateSnapshot,
    ShotContinuityRef,
    ShotPlan,
    ShotPlanBatch,
    ShotValidationContext,
    ShotVisualConstraints,
    SpatialRelationship,
    VisualContinuitySpec,
    build_shot_plan_approval,
    validate_shot_plan,
)


def _basement_bible() -> VisualContinuitySpec:
    return VisualContinuitySpec(
        primary_location_id="abandoned_basement",
        primary_location_description="Abandoned concrete basement with wooden staircase and alcove",
        environment_type="interior",
        time_of_day="night",
        lighting_source="narrow handheld flashlight beam and faint cellar glow",
        lighting_palette="deep charcoal shadows, cold slate blue",
        color_grade="desaturated 35mm analog noir",
        cinematic_style_anchor="claustrophobic nocturnal thriller",
        character_visual_signatures={
            "Mara": "Woman in damp charcoal raincoat carrying silver flashlight"
        },
        forbidden_visual_elements=("sunny meadow", "exterior porch"),
    )


def _telephone_prop(*, state: str = "intact on floor") -> PropStateSnapshot:
    return PropStateSnapshot(
        prop_id="rotary_telephone",
        description="dusty black rotary telephone",
        location_id="abandoned_basement",
        state=state,
        holder=None,
    )


def _build_valid_shot(
    *,
    shot_id: str = "cellar:ep1:s0:v1",
    scene_index: int = 0,
    episode_number: int = 1,
    character_blocking: tuple[CharacterBlocking, ...] | None = None,
    prop_placements: tuple[PropPlacement, ...] | None = None,
    spatial_relationships: tuple[SpatialRelationship, ...] | None = None,
    constraints: ShotVisualConstraints | None = None,
    continuity: ShotContinuityRef | None = None,
    required_visual_evidence: str = (
        "Mara crouched beside the bottom stair riser extending her right hand toward the "
        "old rotary telephone beneath the wooden staircase"
    ),
) -> ShotPlan:
    return ShotPlan(
        shot_id=shot_id,
        episode_number=episode_number,
        scene_index=scene_index,
        plan_version=1,
        script_beat_id=f"ep{episode_number}_beat_{scene_index}",
        narration_excerpt=(
            "Mara cautiously entered the abandoned basement. She noticed an old telephone "
            "beneath the staircase and slowly reached for it."
        ),
        dramatic_purpose="Reveal the impossible working telephone hidden beneath the stairs.",
        required_visual_evidence=required_visual_evidence,
        environment_layout=(
            "Wooden cellar staircase descending left-to-right; recessed concrete alcove "
            "directly beneath the stairs; damp masonry back wall."
        ),
        character_blocking=(
            character_blocking
            if character_blocking is not None
            else (
                CharacterBlocking(
                    character_id="Mara",
                    position_in_scene="left foreground beside the bottom wooden stair riser",
                    body_orientation="angled three-quarters toward the stairwell alcove",
                    gaze_direction="looking down at the rotary telephone under the stairs",
                    pose="crouching low",
                    physical_action="slowly extending right hand toward the telephone handset",
                    interacting_with_props=("rotary_telephone",),
                    facial_expression="wary concentration",
                    wardrobe_anchor="damp charcoal raincoat",
                ),
            )
        ),
        prop_placements=(
            prop_placements
            if prop_placements is not None
            else (
                PropPlacement(
                    prop_id="rotary_telephone",
                    spatial_location="concrete floor directly beneath the wooden staircase",
                    state="intact on floor",
                    interaction_mode="reaching",
                    continuity_note="cord trails into baseboard behind stairs",
                ),
            )
        ),
        spatial_relationships=(
            spatial_relationships
            if spatial_relationships is not None
            else (
                SpatialRelationship(
                    subject_id="Mara",
                    relation="left_of",
                    object_id="staircase",
                    coordinate_frame="CAMERA",
                    mandatory=True,
                    provenance="visual_director",
                ),
                SpatialRelationship(
                    subject_id="rotary_telephone",
                    relation="beneath",
                    object_id="staircase",
                    coordinate_frame="SCENE",
                    mandatory=True,
                    provenance="script_beat",
                ),
                SpatialRelationship(
                    subject_id="Mara",
                    relation="reaching_towards",
                    object_id="rotary_telephone",
                    coordinate_frame="SCENE",
                    mandatory=True,
                    provenance="script_beat",
                ),
                SpatialRelationship(
                    subject_id="Mara",
                    relation="looking_at",
                    object_id="rotary_telephone",
                    coordinate_frame="SCENE",
                    mandatory=True,
                    provenance="script_beat",
                ),
            )
        ),
        camera=CameraComposition(
            shot_size="medium",
            camera_angle="low_angle",
            camera_position="low tripod two meters right of doorway angled into stairwell alcove",
            subject_framing="Mara rule-of-thirds left foreground, telephone lower right midground",
            foreground="weathered timber stair rail edge",
            midground="Mara crouching and reaching toward rotary telephone beneath stairs",
            background="damp poured-concrete basement wall in cold shadow",
            focus_hierarchy="sharp on Mara's reaching hand and rotary telephone; soft masonry bg",
            camera_motion="zoom_in",
        ),
        constraints=(
            constraints
            if constraints is not None
            else ShotVisualConstraints(
                required_visible_details=(
                    "wooden basement staircase above telephone",
                    "Mara's outstretched right hand near handset",
                    "dusty black rotary telephone resting on concrete floor",
                ),
                negative_constraints=("telephone on table", "Mara standing on stairs", "daylight"),
                lighting_requirements="narrow handheld cold LED flashlight beam in night cellar",
                environmental_requirements="windowless abandoned concrete basement interior",
                appearance_constraints=("Mara wears damp charcoal raincoat",),
                style_constraints="desaturated 35mm noir live-action film still",
            )
        ),
        continuity=(
            continuity
            if continuity is not None
            else ShotContinuityRef(
                location_id="abandoned_basement",
                environment_type="interior",
                time_of_day="night",
                previous_reference_scene=None,
                reference_asset_ids=(),
                transition_reason="",
            )
        ),
    )


def _authoritative_context(
    *,
    previous_shot: ShotPlan | None = None,
    prop_state: str = "intact on floor",
    required_relations: tuple[SpatialRelationship, ...] | None = None,
    action_driven_shot: bool = True,
) -> ShotValidationContext:
    return ShotValidationContext(
        known_character_ids=frozenset({"Mara", "Julian"}),
        required_character_ids=frozenset({"Mara"}),
        character_visual_signatures={
            "Mara": "Woman in damp charcoal raincoat carrying silver flashlight",
            "Julian": "Tall man in slate wool trench coat",
        },
        active_props={"rotary_telephone": _telephone_prop(state=prop_state)},
        required_prop_ids=frozenset({"rotary_telephone"}),
        known_environment_entities=frozenset({"staircase", "alcove", "table", "concrete_floor"}),
        required_spatial_relationships=(
            required_relations
            if required_relations is not None
            else (
                SpatialRelationship(
                    subject_id="rotary_telephone",
                    relation="beneath",
                    object_id="staircase",
                    coordinate_frame="SCENE",
                    mandatory=True,
                    provenance="script_beat",
                ),
                SpatialRelationship(
                    subject_id="Mara",
                    relation="reaching_towards",
                    object_id="rotary_telephone",
                    coordinate_frame="SCENE",
                    mandatory=True,
                    provenance="script_beat",
                ),
            )
        ),
        previous_shot=previous_shot,
        visual_continuity=_basement_bible(),
        action_driven_shot=action_driven_shot,
    )


def test_valid_shot_plan_construction_frozen_hashing_and_approval() -> None:
    shot = _build_valid_shot()
    shot_clone = _build_valid_shot()

    # Deterministic canonical SHA-256 across identical instances
    h1 = shot.canonical_sha256()
    h2 = shot_clone.canonical_sha256()
    assert len(h1) == 64
    assert h1 == h2

    # Frozen contract rejects mutation
    with pytest.raises(ValidationError):
        shot.dramatic_purpose = "mutated"  # type: ignore[misc]

    # Extra unknown fields rejected (extra="forbid")
    raw: dict[str, Any] = shot.model_dump(mode="json")
    raw["unexpected_extra_field"] = True
    with pytest.raises(ValidationError):
        ShotPlan.model_validate(raw)

    # Authoritative validation passes and produces hash-bound approval
    report = validate_shot_plan(shot, _authoritative_context())
    assert report.status == "VALID"
    assert report.passed is True
    assert report.violations == ()
    assert report.max_severity is None

    approval = build_shot_plan_approval(
        shot_plan=shot,
        report=report,
        approved_by="scene_contract_validator",
        approved_at=datetime(2026, 12, 31, 7, 0, tzinfo=UTC),
    )
    assert approval.approval_status == "APPROVED"
    assert approval.approved_plan_sha256 == h1
    assert approval.validation_report_sha256 == report.canonical_sha256()
    assert len(approval.canonical_sha256()) == 64


def test_invalid_required_fields_and_self_referencing_spatial_relations_rejected() -> None:
    # Blank required field rejected
    with pytest.raises(ValidationError):
        _build_valid_shot(required_visual_evidence="     ")

    # Self-referencing spatial relationship rejected
    with pytest.raises(ValidationError, match="cannot relate entity"):
        SpatialRelationship(
            subject_id="Mara",
            relation="left_of",
            object_id="mara",
            coordinate_frame="CAMERA",
        )

    # Invalid categorical relation rejected
    with pytest.raises(ValidationError):
        SpatialRelationship(
            subject_id="Mara",
            relation="teleported_past",  # type: ignore[arg-type]
            object_id="staircase",
        )

    # previous_reference_scene >= scene_index rejected on ShotPlan
    with pytest.raises(ValidationError, match="strictly less than scene_index"):
        _build_valid_shot(
            scene_index=1,
            continuity=ShotContinuityRef(
                location_id="abandoned_basement",
                environment_type="interior",
                time_of_day="night",
                previous_reference_scene=1,
            ),
        )


def test_shot_plan_batch_rejects_duplicate_shot_ids_and_scene_indices() -> None:
    s0 = _build_valid_shot(shot_id="cellar:ep1:s0:v1", scene_index=0)
    s1 = _build_valid_shot(shot_id="cellar:ep1:s1:v1", scene_index=1)
    batch = ShotPlanBatch(episode_number=1, shots=(s0, s1))
    assert len(batch.canonical_sha256()) == 64

    # Duplicate shot_id
    s1_dup_id = _build_valid_shot(shot_id="cellar:ep1:s0:v1", scene_index=1)
    with pytest.raises(ValidationError, match="Duplicate shot_id"):
        ShotPlanBatch(episode_number=1, shots=(s0, s1_dup_id))

    # Duplicate scene_index
    s0_dup_idx = _build_valid_shot(shot_id="cellar:ep1:s0:v2", scene_index=0)
    with pytest.raises(ValidationError, match="Duplicate scene_index"):
        ShotPlanBatch(episode_number=1, shots=(s0, s0_dup_idx))


def test_validator_rejects_unknown_entities_missing_props_and_prop_state_mismatch() -> None:
    ctx = _authoritative_context(prop_state="intact on floor")

    # 1. Unknown character & unknown spatial entity
    bad_entities = _build_valid_shot(
        character_blocking=(
            CharacterBlocking(
                character_id="Stranger",
                position_in_scene="left foreground",
                body_orientation="facing stairs",
                gaze_direction="looking at telephone",
                pose="crouching",
                physical_action="reaching toward handset",
                interacting_with_props=("rotary_telephone",),
            ),
        ),
        spatial_relationships=(
            SpatialRelationship(
                subject_id="rotary_telephone",
                relation="beneath",
                object_id="phantom_cabinet",
            ),
        ),
    )
    rep = validate_shot_plan(bad_entities, ctx)
    codes = {v.code for v in rep.violations}
    assert rep.status == "INVALID"
    assert "UNKNOWN_CHARACTER_ID" in codes
    assert "MISSING_REQUIRED_CHARACTER" in codes
    assert "UNKNOWN_SPATIAL_ENTITY" in codes

    # 2. Missing required prop & character referencing absent prop
    missing_prop = _build_valid_shot(prop_placements=())
    rep_mp = validate_shot_plan(missing_prop, ctx)
    codes_mp = {v.code for v in rep_mp.violations}
    assert rep_mp.status == "INVALID"
    assert "MISSING_REQUIRED_PROP" in codes_mp
    assert "ABSENT_INTERACTING_PROP" in codes_mp
    assert "SPATIAL_ENTITY_NOT_IN_SHOT" in codes_mp

    # 3. Prop state mismatch
    wrong_state = _build_valid_shot(
        prop_placements=(
            PropPlacement(
                prop_id="rotary_telephone",
                spatial_location="concrete floor beneath stairs",
                state="smashed to pieces",
                interaction_mode="reaching",
            ),
        )
    )
    rep_ps = validate_shot_plan(wrong_state, ctx)
    assert rep_ps.status == "INVALID"
    assert any(v.code == "PROP_STATE_MISMATCH" for v in rep_ps.violations)


def test_validator_detects_contradictory_and_missing_mandatory_spatial_relationships() -> None:
    ctx = _authoritative_context()

    # 1. Contradictory left_of + right_of and inside + outside on same pair/frame
    contradictory = _build_valid_shot(
        spatial_relationships=(
            SpatialRelationship(
                subject_id="Mara",
                relation="left_of",
                object_id="staircase",
                coordinate_frame="CAMERA",
            ),
            SpatialRelationship(
                subject_id="Mara",
                relation="right_of",
                object_id="staircase",
                coordinate_frame="CAMERA",
            ),
            SpatialRelationship(
                subject_id="rotary_telephone",
                relation="inside",
                object_id="alcove",
                coordinate_frame="SCENE",
            ),
            SpatialRelationship(
                subject_id="rotary_telephone",
                relation="outside",
                object_id="alcove",
                coordinate_frame="SCENE",
            ),
            SpatialRelationship(
                subject_id="rotary_telephone",
                relation="beneath",
                object_id="staircase",
                coordinate_frame="SCENE",
            ),
            SpatialRelationship(
                subject_id="Mara",
                relation="reaching_towards",
                object_id="rotary_telephone",
                coordinate_frame="SCENE",
            ),
        )
    )
    rep = validate_shot_plan(contradictory, ctx)
    assert rep.status == "INVALID"
    contradictions = [v for v in rep.violations if v.code == "CONTRADICTORY_SPATIAL_RELATION"]
    assert len(contradictions) == 2

    # 2. Telephone placed on table instead of mandatory beneath staircase
    wrong_placement = _build_valid_shot(
        spatial_relationships=(
            SpatialRelationship(
                subject_id="rotary_telephone",
                relation="on_top_of",
                object_id="table",
                coordinate_frame="SCENE",
            ),
            SpatialRelationship(
                subject_id="Mara",
                relation="reaching_towards",
                object_id="rotary_telephone",
                coordinate_frame="SCENE",
            ),
        )
    )
    rep_wp = validate_shot_plan(wrong_placement, ctx)
    codes_wp = {v.code for v in rep_wp.violations}
    assert rep_wp.status == "INVALID"
    assert "MISSING_REQUIRED_SPATIAL_RELATION" in codes_wp
    assert "CONFLICTING_MANDATORY_SPATIAL_RELATION" in codes_wp


def test_validator_enforces_continuity_transitions_wardrobe_and_action_representation() -> None:
    prev_shot = _build_valid_shot(shot_id="cellar:ep1:s0:v1", scene_index=0)
    ctx = _authoritative_context(previous_shot=prev_shot)

    # 1. Unexplained location, environment, time, wardrobe, and static-portrait defects
    bad_transition = _build_valid_shot(
        shot_id="cellar:ep1:s1:v1",
        scene_index=1,
        character_blocking=(
            CharacterBlocking(
                character_id="Mara",
                position_in_scene="center frame",
                body_orientation="facing camera",
                gaze_direction="looking at lens",
                pose="standing",
                physical_action="standing still",
                interacting_with_props=("rotary_telephone",),
                wardrobe_anchor="bright red evening gown",
            ),
        ),
        prop_placements=(
            PropPlacement(
                prop_id="rotary_telephone",
                spatial_location="concrete floor beneath stairs",
                state="intact on floor",
                interaction_mode="untouched",
            ),
        ),
        continuity=ShotContinuityRef(
            location_id="front_yard",
            environment_type="exterior",
            time_of_day="day",
            previous_reference_scene=0,
            transition_reason="",
        ),
    )
    rep_bad = validate_shot_plan(bad_transition, ctx)
    codes = {v.code for v in rep_bad.violations}
    assert rep_bad.status == "INVALID"
    assert "UNEXPLAINED_LOCATION_CHANGE" in codes
    assert "UNEXPLAINED_ENVIRONMENT_CHANGE" in codes
    assert "UNEXPLAINED_TIME_CHANGE" in codes
    assert "WARDROBE_SIGNATURE_CONFLICT" in codes
    assert "STATIC_PORTRAIT_FOR_ACTION_SHOT" in codes

    # 2. Intentional transition with explicit transition_reason is accepted
    valid_transition = _build_valid_shot(
        shot_id="cellar:ep1:s1:v1",
        scene_index=1,
        continuity=ShotContinuityRef(
            location_id="upper_hallway",
            environment_type="interior",
            time_of_day="night",
            previous_reference_scene=None,
            transition_reason="Mara climbs the basement stairs into the upper hallway.",
        ),
    )
    rep_ok = validate_shot_plan(valid_transition, ctx)
    assert rep_ok.status == "VALID"
    assert rep_ok.passed is True


def test_ambiguous_or_incomplete_context_returns_unresolved_not_false_failure() -> None:
    shot = _build_valid_shot()
    sparse_context = ShotValidationContext()  # No registry, no props, no env list, no bible

    report = validate_shot_plan(shot, sparse_context)
    assert report.status == "UNRESOLVED"
    assert report.passed is False
    assert report.max_severity == "WARNING"
    assert all(v.severity == "WARNING" for v in report.violations)

    approval = build_shot_plan_approval(
        shot_plan=shot,
        report=report,
        approved_at=datetime(2026, 12, 31, 7, 5, tzinfo=UTC),
    )
    assert approval.approval_status == "PENDING"
