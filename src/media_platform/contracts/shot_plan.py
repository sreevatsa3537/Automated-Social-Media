"""Immutable ShotPlan, spatial relationship, validation report, and approval contracts.

Lives strictly in the Contracts layer (`media_platform.contracts`) so both Content Plane
(`VisualDirector`, `FictionEngine`) and Production Plane (`ScenePlanner`, `MediaProductionPipeline`)
share one authoritative, frozen visual-staging contract without cross-plane coupling.

Design invariants:
- Every model is frozen (`ConfigDict(frozen=True, extra="forbid")`).
- `ShotPlan` represents the intended visual composition and NEVER carries mutable approval state.
- Validation findings (`SceneContractReport`) and approval records (`ShotPlanApproval`) are
  strictly separate contracts bound to `ShotPlan` via its deterministic `canonical_sha256()`.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from media_platform.contracts.production_package import EnvironmentType, TimeOfDay

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

SpatialRelationType = Literal[
    "left_of",
    "right_of",
    "above",
    "below",
    "beneath",
    "behind",
    "in_front_of",
    "inside",
    "outside",
    "adjacent_to",
    "near",
    "touching",
    "holding",
    "looking_at",
    "reaching_towards",
    "on_top_of",
    "facing",
    "leaning_against",
]

CoordinateFrame = Literal["SCENE", "CAMERA"]

PropInteractionMode = Literal[
    "untouched",
    "held",
    "reaching",
    "opening",
    "closing",
    "moving",
    "using",
    "damaged",
]

ShotSize = Literal[
    "extreme_close_up",
    "close_up",
    "medium_close_up",
    "medium",
    "medium_wide",
    "wide",
    "establishing",
]

CameraAngle = Literal[
    "eye_level",
    "low_angle",
    "high_angle",
    "over_the_shoulder",
    "dutch",
    "top_down",
    "worms_eye",
]

CameraMotion = Literal["static", "zoom_in", "zoom_out", "pan_left", "pan_right"]

RelationProvenance = Literal[
    "script_beat",
    "story_bible",
    "prop_ledger",
    "visual_director",
    "continuity",
]

ValidationSeverity = Literal["ERROR", "WARNING"]
SceneContractStatus = Literal["VALID", "INVALID", "UNRESOLVED"]
ShotApprovalStatus = Literal["APPROVED", "REJECTED", "PENDING"]


def _canonical_json_sha256(model: BaseModel) -> str:
    raw = json.dumps(
        model.model_dump(mode="json", by_alias=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode()
    return hashlib.sha256(raw).hexdigest()


def _require_sha256_hex(value: str, *, field_name: str) -> None:
    if not _SHA256_HEX_RE.match(value):
        msg = f"{field_name} must be a 64-character lowercase hexadecimal SHA-256 digest."
        raise ValueError(msg)


def _require_non_blank(value: str, *, field_name: str) -> None:
    if not value.strip():
        msg = f"{field_name} must not be blank or whitespace-only."
        raise ValueError(msg)


class CharacterBlocking(BaseModel):
    """Explicit placement, orientation, gaze, pose, and action of one character in a shot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    character_id: str = Field(min_length=1, max_length=120)
    position_in_scene: str = Field(min_length=3, max_length=240)
    body_orientation: str = Field(min_length=3, max_length=200)
    gaze_direction: str = Field(min_length=3, max_length=200)
    pose: str = Field(min_length=2, max_length=160)
    physical_action: str = Field(min_length=2, max_length=300)
    interacting_with_props: tuple[str, ...] = Field(default_factory=tuple, max_length=12)
    interacting_with_characters: tuple[str, ...] = Field(default_factory=tuple, max_length=12)
    facial_expression: str = Field(default="", max_length=160)
    wardrobe_anchor: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _validate_blocking(self) -> CharacterBlocking:
        _require_non_blank(self.character_id, field_name="character_id")
        _require_non_blank(self.position_in_scene, field_name="position_in_scene")
        _require_non_blank(self.body_orientation, field_name="body_orientation")
        _require_non_blank(self.gaze_direction, field_name="gaze_direction")
        _require_non_blank(self.pose, field_name="pose")
        _require_non_blank(self.physical_action, field_name="physical_action")
        self_key = self.character_id.strip().lower()
        for other in self.interacting_with_characters:
            if not other.strip():
                msg = "interacting_with_characters entries must be non-blank."
                raise ValueError(msg)
            if other.strip().lower() == self_key:
                msg = (
                    f"Character '{self.character_id}' cannot reference itself in "
                    "interacting_with_characters."
                )
                raise ValueError(msg)
        for prop in self.interacting_with_props:
            if not prop.strip():
                msg = "interacting_with_props entries must be non-blank."
                raise ValueError(msg)
        return self


class PropPlacement(BaseModel):
    """Explicit placement, state, and interaction mode of one tracked prop in a shot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prop_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$")
    spatial_location: str = Field(min_length=3, max_length=240)
    state: str = Field(min_length=1, max_length=120)
    interaction_mode: PropInteractionMode = "untouched"
    continuity_note: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _validate_prop(self) -> PropPlacement:
        _require_non_blank(self.spatial_location, field_name="spatial_location")
        _require_non_blank(self.state, field_name="state")
        return self


class SpatialRelationship(BaseModel):
    """Structured subject-predicate-object spatial constraint within a coordinate frame."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject_id: str = Field(min_length=1, max_length=120)
    relation: SpatialRelationType
    object_id: str = Field(min_length=1, max_length=120)
    coordinate_frame: CoordinateFrame = "SCENE"
    mandatory: bool = True
    provenance: RelationProvenance = "visual_director"

    @model_validator(mode="after")
    def _validate_relation(self) -> SpatialRelationship:
        _require_non_blank(self.subject_id, field_name="subject_id")
        _require_non_blank(self.object_id, field_name="object_id")
        if self.subject_id.strip().lower() == self.object_id.strip().lower():
            msg = (
                f"SpatialRelationship cannot relate entity '{self.subject_id}' to itself "
                f"via '{self.relation}'."
            )
            raise ValueError(msg)
        return self


class CameraComposition(BaseModel):
    """Explicit cinematic framing, depth layering, focus hierarchy, and camera movement."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    shot_size: ShotSize
    camera_angle: CameraAngle
    camera_position: str = Field(min_length=3, max_length=240)
    subject_framing: str = Field(min_length=3, max_length=240)
    foreground: str = Field(default="", max_length=240)
    midground: str = Field(min_length=3, max_length=240)
    background: str = Field(default="", max_length=240)
    focus_hierarchy: str = Field(min_length=3, max_length=240)
    camera_motion: CameraMotion = "static"

    @model_validator(mode="after")
    def _validate_camera(self) -> CameraComposition:
        _require_non_blank(self.camera_position, field_name="camera_position")
        _require_non_blank(self.subject_framing, field_name="subject_framing")
        _require_non_blank(self.midground, field_name="midground")
        _require_non_blank(self.focus_hierarchy, field_name="focus_hierarchy")
        return self


class ShotVisualConstraints(BaseModel):
    """Positive/negative visual constraints and shot-level look requirements."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    required_visible_details: tuple[str, ...] = Field(min_length=1, max_length=20)
    negative_constraints: tuple[str, ...] = Field(default_factory=tuple, max_length=30)
    lighting_requirements: str = Field(default="", max_length=300)
    environmental_requirements: str = Field(default="", max_length=300)
    appearance_constraints: tuple[str, ...] = Field(default_factory=tuple, max_length=16)
    style_constraints: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _validate_constraints(self) -> ShotVisualConstraints:
        for detail in self.required_visible_details:
            if not detail.strip():
                msg = "required_visible_details entries must be non-blank."
                raise ValueError(msg)
        return self


class ShotContinuityRef(BaseModel):
    """Setting lock and continuity lineage reference for a single shot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    location_id: str = Field(min_length=1, max_length=96)
    environment_type: EnvironmentType
    time_of_day: TimeOfDay
    previous_reference_scene: int | None = Field(default=None, ge=0)
    reference_asset_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=10)
    transition_reason: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _validate_ref(self) -> ShotContinuityRef:
        _require_non_blank(self.location_id, field_name="location_id")
        return self


class ShotPlan(BaseModel):
    """Immutable, structured visual blueprint for one film shot (zero mutable approval state)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    shot_id: str = Field(min_length=3, max_length=128, pattern=r"^[a-zA-Z0-9:_-]+$")
    episode_number: int = Field(ge=1)
    scene_index: int = Field(ge=0)
    plan_version: int = Field(default=1, ge=1)
    script_beat_id: str = Field(min_length=1, max_length=128)
    narration_excerpt: str = Field(min_length=3, max_length=1200)
    dramatic_purpose: str = Field(min_length=3, max_length=400)
    required_visual_evidence: str = Field(min_length=5, max_length=500)
    environment_layout: str = Field(min_length=5, max_length=600)
    character_blocking: tuple[CharacterBlocking, ...] = Field(default_factory=tuple, max_length=12)
    prop_placements: tuple[PropPlacement, ...] = Field(default_factory=tuple, max_length=16)
    spatial_relationships: tuple[SpatialRelationship, ...] = Field(
        default_factory=tuple, max_length=40
    )
    camera: CameraComposition
    constraints: ShotVisualConstraints
    continuity: ShotContinuityRef

    @model_validator(mode="after")
    def _validate_shot_plan_invariants(self) -> ShotPlan:
        _require_non_blank(self.script_beat_id, field_name="script_beat_id")
        _require_non_blank(self.narration_excerpt, field_name="narration_excerpt")
        _require_non_blank(self.dramatic_purpose, field_name="dramatic_purpose")
        _require_non_blank(self.required_visual_evidence, field_name="required_visual_evidence")
        _require_non_blank(self.environment_layout, field_name="environment_layout")

        seen_chars: set[str] = set()
        for blk in self.character_blocking:
            key = blk.character_id.strip().lower()
            if key in seen_chars:
                msg = f"Duplicate character_id '{blk.character_id}' in shot '{self.shot_id}'."
                raise ValueError(msg)
            seen_chars.add(key)

        seen_props: set[str] = set()
        for prop in self.prop_placements:
            if prop.prop_id in seen_props:
                msg = f"Duplicate prop_id '{prop.prop_id}' in shot '{self.shot_id}'."
                raise ValueError(msg)
            seen_props.add(prop.prop_id)

        if (
            self.continuity.previous_reference_scene is not None
            and self.continuity.previous_reference_scene >= self.scene_index
        ):
            msg = (
                f"previous_reference_scene ({self.continuity.previous_reference_scene}) "
                f"must be strictly less than scene_index ({self.scene_index})."
            )
            raise ValueError(msg)

        return self

    def canonical_sha256(self) -> str:
        """Compute deterministic SHA-256 over key-sorted canonical JSON."""
        return _canonical_json_sha256(self)


class ShotPlanBatch(BaseModel):
    """Structured multi-shot batch suitable for a single batched VisualDirector LLM response."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    episode_number: int = Field(ge=1)
    shots: tuple[ShotPlan, ...] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _validate_batch_uniqueness(self) -> ShotPlanBatch:
        seen_shot_ids: set[str] = set()
        seen_scene_indices: set[int] = set()
        for shot in self.shots:
            if shot.episode_number != self.episode_number:
                msg = (
                    f"Shot '{shot.shot_id}' has episode_number={shot.episode_number}, "
                    f"expected batch episode_number={self.episode_number}."
                )
                raise ValueError(msg)
            if shot.shot_id in seen_shot_ids:
                msg = f"Duplicate shot_id '{shot.shot_id}' in ShotPlanBatch."
                raise ValueError(msg)
            seen_shot_ids.add(shot.shot_id)
            if shot.scene_index in seen_scene_indices:
                msg = f"Duplicate scene_index {shot.scene_index} in ShotPlanBatch."
                raise ValueError(msg)
            seen_scene_indices.add(shot.scene_index)
        return self

    def canonical_sha256(self) -> str:
        """Compute deterministic SHA-256 over key-sorted canonical JSON."""
        return _canonical_json_sha256(self)


class SceneContractViolation(BaseModel):
    """Machine-readable deterministic validation defect or ambiguity warning on a ShotPlan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=2, max_length=64, pattern=r"^[A-Z0-9_]+$")
    severity: ValidationSeverity
    field_path: str = Field(default="", max_length=160)
    message: str = Field(min_length=5, max_length=500)
    evidence: str = Field(default="", max_length=400)
    corrective_suggestion: str = Field(min_length=5, max_length=400)


class SceneContractReport(BaseModel):
    """Deterministic pre-generation validation verdict for an immutable ShotPlan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    shot_id: str = Field(min_length=3, max_length=128)
    shot_plan_sha256: str = Field(min_length=64, max_length=64)
    status: SceneContractStatus
    violations: tuple[SceneContractViolation, ...] = Field(default_factory=tuple)
    corrective_suggestions: tuple[str, ...] = Field(default_factory=tuple)
    validator_version: str = Field(default="1.0.0", min_length=1, max_length=32)

    @model_validator(mode="after")
    def _validate_report(self) -> SceneContractReport:
        _require_sha256_hex(self.shot_plan_sha256, field_name="shot_plan_sha256")
        return self

    @property
    def passed(self) -> bool:
        """True only when status is strictly VALID (zero ERRORs and zero unresolved WARNINGs)."""
        return self.status == "VALID"

    @property
    def max_severity(self) -> ValidationSeverity | None:
        """Return highest severity across recorded violations, or None when clean."""
        if any(v.severity == "ERROR" for v in self.violations):
            return "ERROR"
        if any(v.severity == "WARNING" for v in self.violations):
            return "WARNING"
        return None

    def canonical_sha256(self) -> str:
        """Compute deterministic SHA-256 over key-sorted canonical JSON."""
        return _canonical_json_sha256(self)


class ShotPlanApproval(BaseModel):
    """Immutable approval record cryptographically bound to a ShotPlan and validation report."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    shot_id: str = Field(min_length=3, max_length=128)
    approved_plan_sha256: str = Field(min_length=64, max_length=64)
    approval_status: ShotApprovalStatus
    validation_report_sha256: str = Field(min_length=64, max_length=64)
    validator_version: str = Field(min_length=1, max_length=32)
    approved_by: str = Field(min_length=1, max_length=128)
    approved_at: datetime
    notes: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _validate_approval(self) -> ShotPlanApproval:
        _require_sha256_hex(self.approved_plan_sha256, field_name="approved_plan_sha256")
        _require_sha256_hex(
            self.validation_report_sha256, field_name="validation_report_sha256"
        )
        if self.approved_at.tzinfo is None:
            msg = "approved_at must be timezone-aware (UTC)."
            raise ValueError(msg)
        return self

    def canonical_sha256(self) -> str:
        """Compute deterministic SHA-256 over key-sorted canonical JSON."""
        return _canonical_json_sha256(self)


def build_shot_plan_approval(
    *,
    shot_plan: ShotPlan,
    report: SceneContractReport,
    approved_by: str = "scene_contract_validator",
    approved_at: datetime | None = None,
    notes: str = "",
) -> ShotPlanApproval:
    """Derive a hash-bound `ShotPlanApproval` from an immutable `ShotPlan` and report."""
    plan_hash = shot_plan.canonical_sha256()
    if report.shot_id != shot_plan.shot_id or report.shot_plan_sha256 != plan_hash:
        msg = (
            f"SceneContractReport ({report.shot_id}) does not match ShotPlan "
            f"({shot_plan.shot_id}, sha={plan_hash[:12]})."
        )
        raise ValueError(msg)

    status_map: dict[SceneContractStatus, ShotApprovalStatus] = {
        "VALID": "APPROVED",
        "UNRESOLVED": "PENDING",
        "INVALID": "REJECTED",
    }
    ts = (approved_at or datetime.now(UTC)).astimezone(UTC)
    return ShotPlanApproval(
        shot_id=shot_plan.shot_id,
        approved_plan_sha256=plan_hash,
        approval_status=status_map[report.status],
        validation_report_sha256=report.canonical_sha256(),
        validator_version=report.validator_version,
        approved_by=approved_by,
        approved_at=ts,
        notes=notes,
    )
