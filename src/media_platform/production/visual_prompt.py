"""Pure deterministic ShotPlan-to-visual-prompt compiler for the Production Plane.

Translates an immutable, validated `ShotPlan` into an explicit, provider-independent visual
generation specification without calling any LLM or injecting vendor-specific syntax.
"""

from __future__ import annotations

from media_platform.contracts.shot_plan import CharacterBlocking, PropPlacement, ShotPlan


def _format_character_blocking(blk: CharacterBlocking) -> str:
    parts: list[str] = [
        f"{blk.character_id} at {blk.position_in_scene.strip()}",
        f"facing {blk.body_orientation.strip()}",
        f"gaze {blk.gaze_direction.strip()}",
        f"pose {blk.pose.strip()}",
        f"action: {blk.physical_action.strip()}",
    ]
    if blk.facial_expression.strip():
        parts.append(f"expression: {blk.facial_expression.strip()}")
    if blk.wardrobe_anchor.strip():
        parts.append(f"wardrobe: {blk.wardrobe_anchor.strip()}")
    if blk.interacting_with_props:
        props_csv = ", ".join(p.strip() for p in blk.interacting_with_props if p.strip())
        if props_csv:
            parts.append(f"interacting with props [{props_csv}]")
    if blk.interacting_with_characters:
        chars_csv = ", ".join(c.strip() for c in blk.interacting_with_characters if c.strip())
        if chars_csv:
            parts.append(f"interacting with [{chars_csv}]")
    return ", ".join(parts)


def _format_prop_placement(prop: PropPlacement) -> str:
    parts: list[str] = [
        f"{prop.prop_id} at {prop.spatial_location.strip()}",
        f"state={prop.state.strip()}",
        f"interaction={prop.interaction_mode}",
    ]
    if prop.continuity_note.strip():
        parts.append(f"note: {prop.continuity_note.strip()}")
    return ", ".join(parts)


def compile_shot_plan_visual_prompt(shot_plan: ShotPlan) -> str:
    """Deterministically compile an approved `ShotPlan` into a provider-independent visual prompt.

    Ordering prioritizes cinematic composition, setting, lighting, character blocking, props,
    explicit spatial relationships, visual evidence, constraints, and continuity without
    fabricating any missing or empty source fields.
    """
    sections: list[str] = []

    cam = shot_plan.camera
    cam_bits = [
        f"{cam.shot_size.replace('_', ' ')} shot",
        f"{cam.camera_angle.replace('_', ' ')} angle",
        f"camera position: {cam.camera_position.strip()}",
        f"framing: {cam.subject_framing.strip()}",
        f"motion: {cam.camera_motion.replace('_', ' ')}",
    ]
    sections.append(f"Camera: {'; '.join(cam_bits)}.")

    depth_bits: list[str] = []
    if cam.foreground.strip():
        depth_bits.append(f"foreground={cam.foreground.strip()}")
    depth_bits.append(f"midground={cam.midground.strip()}")
    if cam.background.strip():
        depth_bits.append(f"background={cam.background.strip()}")
    depth_bits.append(f"focus={cam.focus_hierarchy.strip()}")
    sections.append(f"Composition: {'; '.join(depth_bits)}.")

    cont = shot_plan.continuity
    env_bits = [
        f"location={cont.location_id.strip()}",
        f"environment={cont.environment_type}",
        f"time={cont.time_of_day}",
        f"layout: {shot_plan.environment_layout.strip()}",
    ]
    if shot_plan.constraints.environmental_requirements.strip():
        env_bits.append(
            f"environment constraints: {shot_plan.constraints.environmental_requirements.strip()}"
        )
    sections.append(f"Setting: {'; '.join(env_bits)}.")

    look_bits: list[str] = []
    if shot_plan.constraints.lighting_requirements.strip():
        look_bits.append(f"lighting: {shot_plan.constraints.lighting_requirements.strip()}")
    if shot_plan.constraints.style_constraints.strip():
        look_bits.append(f"style: {shot_plan.constraints.style_constraints.strip()}")
    if look_bits:
        sections.append(f"Lighting & Style: {'; '.join(look_bits)}.")

    if shot_plan.character_blocking:
        rendered_chars = [_format_character_blocking(b) for b in shot_plan.character_blocking]
        sections.append(f"Characters: {' | '.join(rendered_chars)}.")

    appearance_items = [
        a.strip() for a in shot_plan.constraints.appearance_constraints if a.strip()
    ]
    if appearance_items:
        sections.append(f"Appearance constraints: {'; '.join(appearance_items)}.")

    if shot_plan.prop_placements:
        rendered_props = [_format_prop_placement(p) for p in shot_plan.prop_placements]
        sections.append(f"Props: {' | '.join(rendered_props)}.")

    if shot_plan.spatial_relationships:
        rel_items = [
            f"{r.subject_id.strip()} {r.relation} {r.object_id.strip()} ({r.coordinate_frame})"
            for r in shot_plan.spatial_relationships
        ]
        sections.append(f"Spatial relationships: {'; '.join(rel_items)}.")

    sections.append(f"Required visual evidence: {shot_plan.required_visual_evidence.strip()}.")
    sections.append(f"Dramatic purpose: {shot_plan.dramatic_purpose.strip()}.")
    sections.append(f"Narration context: {shot_plan.narration_excerpt.strip()}.")

    pos_details = [
        d.strip() for d in shot_plan.constraints.required_visible_details if d.strip()
    ]
    if pos_details:
        sections.append(f"Required visible details: {'; '.join(pos_details)}.")

    neg_details = [n.strip() for n in shot_plan.constraints.negative_constraints if n.strip()]
    if neg_details:
        sections.append(f"Negative constraints (avoid): {', '.join(neg_details)}.")

    cont_bits: list[str] = []
    if cont.previous_reference_scene is not None:
        cont_bits.append(f"match prior scene {cont.previous_reference_scene}")
    if cont.reference_asset_ids:
        refs = ", ".join(r.strip() for r in cont.reference_asset_ids if r.strip())
        if refs:
            cont_bits.append(f"references=[{refs}]")
    if cont.transition_reason.strip():
        cont_bits.append(f"transition: {cont.transition_reason.strip()}")
    if cont_bits:
        sections.append(f"Continuity: {'; '.join(cont_bits)}.")

    return " ".join(sections)
