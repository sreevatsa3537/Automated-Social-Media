"""Immutable multimodal Visual QA contracts bound to ShotPlan and visual asset digests.

Lives strictly in the Contracts layer (`media_platform.contracts`) so both External adapters
(`GeminiShotPlanVisualQAReviewer`) and Production Plane (`MediaProductionPipeline`, contact sheet,
worker reporting) share one authoritative, frozen QA contract without cross-plane coupling.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ZERO_USD = Decimal("0.000000")

VisualQAStatus = Literal["PASS", "FAIL", "UNVERIFIED", "NEEDS_HUMAN_REVIEW"]
VisualQACheckStatus = Literal["PASS", "FAIL", "UNCERTAIN", "NOT_APPLICABLE"]
VisualQACheckCategory = Literal[
    "character_presence",
    "character_position",
    "body_orientation",
    "gaze_direction",
    "physical_action_pose",
    "character_object_interaction",
    "prop_presence",
    "prop_spatial_position",
    "prop_state",
    "spatial_relationships",
    "environment_layout",
    "lighting_time_of_day",
    "camera_framing_composition",
    "required_visible_evidence",
    "forbidden_visual_elements",
]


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


class VisualQACheckResult(BaseModel):
    """Single structured visual check comparing observed pixels against a ShotPlan requirement."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    check_id: VisualQACheckCategory
    expected_condition: str = Field(min_length=3, max_length=400)
    observed_visual_evidence: str = Field(min_length=3, max_length=500)
    status: VisualQACheckStatus
    confidence: float = Field(ge=0.0, le=1.0)
    explanation: str = Field(min_length=3, max_length=500)
    mandatory: bool = True

    @model_validator(mode="after")
    def _validate_non_blank(self) -> VisualQACheckResult:
        if not self.expected_condition.strip():
            msg = "expected_condition must not be blank."
            raise ValueError(msg)
        if not self.observed_visual_evidence.strip():
            msg = "observed_visual_evidence must not be blank."
            raise ValueError(msg)
        if not self.explanation.strip():
            msg = "explanation must not be blank."
            raise ValueError(msg)
        return self


class ShotVisualQAResult(BaseModel):
    """Immutable multimodal QA verdict bound to exact ShotPlan and visual asset SHA-256 digests."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    shot_id: str = Field(min_length=3, max_length=128)
    shot_plan_sha256: str = Field(min_length=64, max_length=64)
    visual_sha256: str = Field(min_length=64, max_length=64)
    reviewer_provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(default="", max_length=64)
    status: VisualQAStatus
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    checks: tuple[VisualQACheckResult, ...] = Field(default_factory=tuple)
    summary: str = Field(min_length=3, max_length=800)
    corrective_instructions: tuple[str, ...] = Field(default_factory=tuple, max_length=12)
    regeneration_attempts: int = Field(default=0, ge=0)
    human_review_required: bool = True
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    latency_ms: int = Field(default=0, ge=0)
    cost_usd: Decimal = Field(default=_ZERO_USD, ge=Decimal("0"))

    @model_validator(mode="after")
    def _validate_hashes_and_verdict(self) -> ShotVisualQAResult:
        _require_sha256_hex(self.shot_plan_sha256, field_name="shot_plan_sha256")
        _require_sha256_hex(self.visual_sha256, field_name="visual_sha256")
        if self.status == "PASS" and not self.checks:
            msg = "ShotVisualQAResult with status='PASS' requires at least one verified check."
            raise ValueError(msg)
        return self

    def canonical_sha256(self) -> str:
        """Compute deterministic SHA-256 over key-sorted canonical JSON."""
        return _canonical_json_sha256(self)


class BatchVisualQAReport(BaseModel):
    """Immutable episode-level aggregate report across all ShotPlan visual QA inspections."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_results: tuple[ShotVisualQAResult, ...] = Field(default_factory=tuple)
    overall_status: VisualQAStatus
    passed_count: int = Field(default=0, ge=0)
    failed_count: int = Field(default=0, ge=0)
    unverified_count: int = Field(default=0, ge=0)
    needs_human_review_count: int = Field(default=0, ge=0)
    total_reviewer_requests: int = Field(default=0, ge=0)
    total_input_tokens: int = Field(default=0, ge=0)
    total_output_tokens: int = Field(default=0, ge=0)
    total_latency_ms: int = Field(default=0, ge=0)
    total_cost_usd: Decimal = Field(default=_ZERO_USD, ge=Decimal("0"))
    total_regenerations: int = Field(default=0, ge=0)
    human_review_required: bool = True

    def canonical_sha256(self) -> str:
        """Compute deterministic SHA-256 over key-sorted canonical JSON."""
        return _canonical_json_sha256(self)


def build_batch_visual_qa_report(
    scene_results: Sequence[ShotVisualQAResult],
    *,
    total_reviewer_requests: int | None = None,
    total_input_tokens: int | None = None,
    total_output_tokens: int | None = None,
    total_latency_ms: int | None = None,
    total_cost_usd: Decimal | None = None,
) -> BatchVisualQAReport:
    """Aggregate per-scene `ShotVisualQAResult` verdicts into a conservative batch report."""
    ordered = tuple(sorted(scene_results, key=lambda r: r.scene_index))
    passed_count = sum(1 for r in ordered if r.status == "PASS")
    failed_count = sum(1 for r in ordered if r.status == "FAIL")
    unverified_count = sum(1 for r in ordered if r.status == "UNVERIFIED")
    needs_human_count = sum(1 for r in ordered if r.status == "NEEDS_HUMAN_REVIEW")

    if not ordered:
        overall: VisualQAStatus = "UNVERIFIED"
    elif failed_count > 0:
        overall = "FAIL"
    elif needs_human_count > 0:
        overall = "NEEDS_HUMAN_REVIEW"
    elif unverified_count > 0:
        overall = "UNVERIFIED"
    else:
        overall = "PASS"

    req_count = (
        total_reviewer_requests
        if total_reviewer_requests is not None
        else sum(1 + r.regeneration_attempts for r in ordered if r.reviewer_provider != "none")
    )
    in_tok = (
        total_input_tokens
        if total_input_tokens is not None
        else sum(r.input_tokens for r in ordered)
    )
    out_tok = (
        total_output_tokens
        if total_output_tokens is not None
        else sum(r.output_tokens for r in ordered)
    )
    lat_ms = (
        total_latency_ms if total_latency_ms is not None else sum(r.latency_ms for r in ordered)
    )
    cost = (
        total_cost_usd
        if total_cost_usd is not None
        else sum((r.cost_usd for r in ordered), start=_ZERO_USD)
    )
    regens = sum(r.regeneration_attempts for r in ordered)

    # Human approval before publication remains mandatory even when all checks PASS.
    return BatchVisualQAReport(
        scene_results=ordered,
        overall_status=overall,
        passed_count=passed_count,
        failed_count=failed_count,
        unverified_count=unverified_count,
        needs_human_review_count=needs_human_count,
        total_reviewer_requests=req_count,
        total_input_tokens=in_tok,
        total_output_tokens=out_tok,
        total_latency_ms=lat_ms,
        total_cost_usd=cost,
        total_regenerations=regens,
        human_review_required=True,
    )
