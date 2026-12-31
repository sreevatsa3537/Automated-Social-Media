"""Deterministic compatible visual reference selector for Production Plane image conditioning.

Selects the most recent compatible reference image using authoritative metadata across:
- Location, environment type, time of day, and lighting compatibility
- Shared character identity, appearance, and wardrobe anchors
- Recurring prop state compatibility
- Transition semantics
- Local file existence, raster image format, and live SHA-256 integrity
- Actual visual adapter reference-conditioning support

Never selects a reference merely because it is scene 0 or the most recent asset, and never
passes a reference image to an adapter that does not support reference conditioning.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from media_platform.contracts.production_package import VisualContinuitySpec
from media_platform.ports.media import SceneVisualResult, VisualReferenceCandidate
from media_platform.production.schemas import PlannedScene

_RASTER_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_CHUNK_SIZE = 1024 * 1024
_WORD_RE = re.compile(r"[a-z0-9]+")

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
        "damp",
        "old",
        "new",
        "long",
        "short",
    }
)
_DAYLIGHT_RE = re.compile(
    r"\b(?:bright\s+daylight|midday\s+sun|sunny|broad\s+daylight|direct\s+sunlight)\b",
    re.IGNORECASE,
)
_NIGHT_LIGHT_RE = re.compile(
    r"\b(?:night|nocturnal|flashlight|moonlight|midnight|dark\s+cellar|low-key)\b",
    re.IGNORECASE,
)


def _norm(text: str) -> str:
    return " ".join(text.strip().lower().split())


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _wardrobe_conflicts(anchor_a: str, anchor_b: str) -> bool:
    tokens_a = {t for t in _WORD_RE.findall(anchor_a.lower()) if len(t) >= 3} - _WARDROBE_STOPWORDS
    tokens_b = {t for t in _WORD_RE.findall(anchor_b.lower()) if len(t) >= 3} - _WARDROBE_STOPWORDS
    if not tokens_a or not tokens_b:
        return False
    colors_a = tokens_a.intersection(_COLOR_TOKENS)
    colors_b = tokens_b.intersection(_COLOR_TOKENS)
    if colors_a and colors_b and colors_a.isdisjoint(colors_b):
        return True
    return tokens_a.isdisjoint(tokens_b)


def _lighting_conflicts(light_a: str, light_b: str) -> bool:
    if not light_a.strip() or not light_b.strip():
        return False
    a_day = bool(_DAYLIGHT_RE.search(light_a))
    b_day = bool(_DAYLIGHT_RE.search(light_b))
    a_night = bool(_NIGHT_LIGHT_RE.search(light_a))
    b_night = bool(_NIGHT_LIGHT_RE.search(light_b))
    return (a_day and b_night and not b_day) or (b_day and a_night and not a_day)


def _extract_target_metadata(
    scene: PlannedScene,
    visual_continuity: VisualContinuitySpec | None,
) -> tuple[str, str, str, str, tuple[str, ...], dict[str, str], dict[str, str], int | None]:
    """Extract authoritative (loc, env, time, lighting, chars, wardrobes, props, ref_idx)."""
    loc_id = ""
    env_type = ""
    time_of_day = ""
    lighting = ""
    chars: list[str] = []
    wardrobes: dict[str, str] = {}
    props: dict[str, str] = {}
    ref_scene_idx: int | None = None

    if visual_continuity is not None:
        loc_id = visual_continuity.primary_location_id
        env_type = visual_continuity.environment_type
        time_of_day = visual_continuity.time_of_day
        lighting = visual_continuity.lighting_palette
        for cname, sig in visual_continuity.character_visual_signatures.items():
            wardrobes[_norm(cname)] = sig

    if scene.continuity is not None:
        loc_id = scene.continuity.location_id or loc_id
        env_type = scene.continuity.environment_type or env_type
        time_of_day = scene.continuity.time_of_day or time_of_day
        if scene.continuity.lighting_override.strip():
            lighting = scene.continuity.lighting_override.strip()
        chars.extend(scene.continuity.characters_present)
        for ps in scene.continuity.prop_states:
            props[_norm(ps.prop_id)] = ps.state
        ref_scene_idx = scene.continuity.reference_scene_index

    if scene.shot_plan is not None:
        sp = scene.shot_plan
        loc_id = sp.continuity.location_id or loc_id
        env_type = sp.continuity.environment_type or env_type
        time_of_day = sp.continuity.time_of_day or time_of_day
        if sp.constraints.lighting_requirements.strip():
            lighting = sp.constraints.lighting_requirements.strip()
        if sp.continuity.previous_reference_scene is not None:
            ref_scene_idx = sp.continuity.previous_reference_scene
        for blk in sp.character_blocking:
            if blk.character_id not in chars:
                chars.append(blk.character_id)
            if blk.wardrobe_anchor.strip():
                wardrobes[_norm(blk.character_id)] = blk.wardrobe_anchor.strip()
        for prop in sp.prop_placements:
            props[_norm(prop.prop_id)] = prop.state

    return (
        loc_id,
        env_type,
        time_of_day,
        lighting,
        tuple(dict.fromkeys(chars)),
        wardrobes,
        props,
        ref_scene_idx,
    )


class ReferenceSelectionDecision(BaseModel):
    """Auditable result of deterministic visual reference selection."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    selected: VisualReferenceCandidate | None = None
    score: float = Field(default=0.0, ge=0.0)
    reason: str = Field(min_length=1, max_length=300)
    rejected_candidates: dict[str, str] = Field(default_factory=dict)


def build_scene_visual_provenance_metadata(
    *,
    scene: PlannedScene,
    visual: SceneVisualResult,
    visual_continuity: VisualContinuitySpec | None = None,
    series_slug: str = "",
    episode_number: int | None = None,
    object_key: str = "",
) -> dict[str, Any]:
    """Build reference-ready `Artifact.provenance_metadata` for a generated scene visual."""
    (
        loc_id,
        env_type,
        time_of_day,
        lighting,
        chars,
        wardrobes,
        props,
        _ref_idx,
    ) = _extract_target_metadata(scene, visual_continuity)
    shot_plan_sha = scene.shot_plan.canonical_sha256() if scene.shot_plan is not None else ""
    return {
        "scene_index": scene.scene_index,
        "series_slug": series_slug,
        "episode_number": episode_number,
        "location_id": loc_id,
        "environment_type": env_type,
        "time_of_day": time_of_day,
        "lighting_summary": lighting,
        "characters_present": list(chars),
        "wardrobe_anchors": dict(wardrobes),
        "prop_states": dict(props),
        "shot_plan_sha256": shot_plan_sha,
        "visual_sha256": visual.sha256_hash.lower(),
        "object_key": object_key,
    }


def build_scene_reference_candidate(
    *,
    scene: PlannedScene,
    visual: SceneVisualResult,
    visual_continuity: VisualContinuitySpec | None = None,
    series_slug: str = "",
    episode_number: int | None = None,
) -> VisualReferenceCandidate | None:
    """Create a `VisualReferenceCandidate` from a verified current-episode raster scene image."""
    if visual.media_type != "image" or visual.asset_path.suffix.lower() not in _RASTER_EXTENSIONS:
        return None
    (
        loc_id,
        env_type,
        time_of_day,
        lighting,
        chars,
        wardrobes,
        props,
        _ref_idx,
    ) = _extract_target_metadata(scene, visual_continuity)
    shot_plan_sha = scene.shot_plan.canonical_sha256() if scene.shot_plan is not None else ""
    return VisualReferenceCandidate(
        reference_id=f"scene:{scene.scene_index}",
        source_kind="current_episode_scene",
        image_path=visual.asset_path,
        sha256_hash=visual.sha256_hash.lower(),
        scene_index=scene.scene_index,
        episode_number=episode_number,
        series_slug=series_slug,
        location_id=loc_id,
        environment_type=env_type,
        time_of_day=time_of_day,
        lighting_summary=lighting,
        characters_present=chars,
        wardrobe_anchors=wardrobes,
        prop_states=props,
        shot_plan_sha256=shot_plan_sha,
        recency_rank=1_000_000 + scene.scene_index,
    )


def evaluate_reference_compatibility(
    *,
    target_scene: PlannedScene,
    candidate: VisualReferenceCandidate,
    visual_continuity: VisualContinuitySpec | None = None,
) -> tuple[bool, float, str]:
    """Deterministically verify compatibility and integrity of one visual reference candidate."""
    if candidate.image_path.suffix.lower() not in _RASTER_EXTENSIONS:
        return False, 0.0, "unsupported_media_format"
    if not candidate.image_path.is_file():
        return False, 0.0, "missing_asset_file"
    live_sha = _sha256_file(candidate.image_path)
    if not hmac.compare_digest(live_sha, candidate.sha256_hash.lower()):
        return False, 0.0, "corrupt_sha256"

    (
        target_loc,
        target_env,
        target_time,
        target_lighting,
        target_chars,
        target_wardrobes,
        target_props,
        explicit_ref_scene,
    ) = _extract_target_metadata(target_scene, visual_continuity)

    # Reject if scene/candidate setting metadata is missing or contradicts target setting
    if target_loc:
        if not candidate.location_id.strip():
            return False, 0.0, "missing_location_metadata"
        if _norm(candidate.location_id) != _norm(target_loc):
            return False, 0.0, "location_mismatch"

    if target_env:
        if not candidate.environment_type.strip():
            return False, 0.0, "missing_environment_metadata"
        if _norm(candidate.environment_type) != _norm(target_env):
            return False, 0.0, "environment_mismatch"

    if target_time:
        if not candidate.time_of_day.strip():
            return False, 0.0, "missing_time_of_day_metadata"
        if _norm(candidate.time_of_day) != _norm(target_time):
            return False, 0.0, "time_of_day_mismatch"

    if _lighting_conflicts(target_lighting, candidate.lighting_summary):
        return False, 0.0, "lighting_mismatch"

    # Character appearance & wardrobe compatibility for shared characters
    target_char_norms = {_norm(c) for c in target_chars}
    cand_char_norms = {_norm(c) for c in candidate.characters_present}
    cand_wardrobes_norm = {_norm(k): v for k, v in candidate.wardrobe_anchors.items()}
    shared_chars = target_char_norms.intersection(cand_char_norms)

    for cname in shared_chars:
        tw = target_wardrobes.get(cname, "")
        cw = cand_wardrobes_norm.get(cname, "")
        if tw and cw and _wardrobe_conflicts(tw, cw):
            return False, 0.0, f"wardrobe_conflict:{cname}"

    # Recurring prop state compatibility for shared props
    cand_props_norm = {_norm(k): v for k, v in candidate.prop_states.items()}
    shared_props = set(target_props.keys()).intersection(cand_props_norm.keys())
    for pid in shared_props:
        if _norm(target_props[pid]) != _norm(cand_props_norm[pid]):
            return False, 0.0, f"prop_state_conflict:{pid}"

    score = 10.0
    score += 2.0 * float(len(shared_chars))
    score += 1.5 * float(len(shared_props))
    if (
        explicit_ref_scene is not None
        and candidate.source_kind == "current_episode_scene"
        and candidate.scene_index == explicit_ref_scene
    ):
        score += 0.5
    return True, round(score, 2), "compatible"


def select_compatible_visual_reference(
    *,
    target_scene: PlannedScene,
    candidates: Sequence[VisualReferenceCandidate],
    adapter_supports_reference: bool,
    visual_continuity: VisualContinuitySpec | None = None,
) -> ReferenceSelectionDecision:
    """Select the most recent compatible reference candidate, or None if none qualify."""
    if not adapter_supports_reference:
        return ReferenceSelectionDecision(
            selected=None,
            score=0.0,
            reason="adapter_does_not_support_reference_conditioning",
        )

    if not candidates:
        return ReferenceSelectionDecision(
            selected=None,
            score=0.0,
            reason="no_reference_candidates_available",
        )

    compatible: list[tuple[int, float, VisualReferenceCandidate]] = []
    rejected: dict[str, str] = {}

    for cand in candidates:
        ok, score, reason = evaluate_reference_compatibility(
            target_scene=target_scene,
            candidate=cand,
            visual_continuity=visual_continuity,
        )
        if ok:
            compatible.append((cand.recency_rank, score, cand))
        else:
            rejected[cand.reference_id] = reason

    if not compatible:
        return ReferenceSelectionDecision(
            selected=None,
            score=0.0,
            reason="no_compatible_reference",
            rejected_candidates=rejected,
        )

    # Prefer the most recent compatible candidate (tie-breaking on highest compatibility score)
    compatible.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, best_score, best_cand = compatible[0]
    return ReferenceSelectionDecision(
        selected=best_cand,
        score=best_score,
        reason=f"selected:{best_cand.reference_id}",
        rejected_candidates=rejected,
    )
