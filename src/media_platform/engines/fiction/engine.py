"""FictionEngine orchestrator: causal narrative planning, continuity validation & packaging."""

from __future__ import annotations

import uuid
from decimal import Decimal

from media_platform.contracts.production_package import (
    AudioMixDirective,
    EnvironmentType,
    NarratorVoiceConfig,
    ProductionPackage,
    ProductionPackageV1,
    ProductionPackageV2,
    PropStateSnapshot,
    PublishMetadata,
    SceneContinuityMetadata,
    SceneDirective,
    SceneDirectiveV2,
    TimeOfDay,
    VisualContinuitySpec,
)
from media_platform.core.constants import MAX_FILM_DURATION_SEC
from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.fiction import EpistemicState
from media_platform.engines.fiction.continuity import (
    DeterministicContinuityValidator,
    NarrativeContinuityCritic,
    ValidatorConfig,
)
from media_platform.engines.fiction.schemas import (
    ContinuityReport,
    ContinuityViolation,
    EpisodeScriptDraft,
    FictionEpisodeResult,
    PropRecord,
    SeasonArcPlan,
    StoryBibleSnapshot,
)
from media_platform.engines.fiction.story_bible import StoryBibleRepositoryPort
from media_platform.engines.fiction.visual_director import VisualDirector
from media_platform.ports.llm import StructuredLLMGeneratorPort

logger = get_logger(__name__)

MAX_SCRIPT_REVISIONS = 2  # Hard cap per Risk Register R-03
_ZERO_USD = Decimal("0.000000")


def _build_episode_system_prompt(
    *,
    target_duration_sec: int,
    max_duration_sec: int,
) -> str:
    """Duration-aware causal storytelling prompt replacing the legacy fixed 45s prompt."""
    bounded_max = min(MAX_FILM_DURATION_SEC, max(15, max_duration_sec))
    bounded_target = min(bounded_max, max(15, target_duration_sec))
    return (
        f"You are writing a tightly plotted, causally connected vertical thriller film targeting "
        f"~{bounded_target} seconds (absolute hard maximum {bounded_max} seconds; never exceed "
        f"{MAX_FILM_DURATION_SEC}s). Structure the arc through clear causal progression adapted "
        "to the target length: (1) hook anomaly, (2) protagonist goal, (3) personal stakes, "
        "(4) discovery, (5) escalation, (6) consequential decision, (7) consequence, "
        "(8) reversal reframing an earlier clue, and (9) payoff tied back to the opening hook. "
        "Every beat MUST connect causally from the previous beat (`cause_from_previous_beat`) "
        "and produce concrete information or consequence — never write a disconnected sequence "
        "of eerie props. Track newly introduced props in `initial_props` (never redeclare "
        "already-active historical props) and mutate props via `prop_changes` with explicit "
        "reasons. Obey the Story Bible epistemic matrix, historical clues, and Visual Continuity "
        "Bible strictly: preserve location, interior/exterior lock, and time of day unless a beat "
        "declares an explicit `transition_reason`. Zero AI thriller cliches. Return strict "
        "EpisodeScriptDraft JSON."
    )


def _format_story_bible_context(snapshot: StoryBibleSnapshot, episode_number: int) -> str:
    """Render a compact, structured Story Bible prompt block including props & clue ledgers."""
    lines = [
        f"SERIES: {snapshot.series_title} (slug={snapshot.series_slug})",
        f"PREMISE: {snapshot.premise}",
        f"TONE GUIDE: {snapshot.tone_guide}",
        f"TARGET EPISODE: {episode_number} of {snapshot.total_planned_episodes}",
        f"MAX FILM DURATION CAP: {min(MAX_FILM_DURATION_SEC, snapshot.max_film_duration_sec)}s",
    ]
    if snapshot.narrator_voice_profile_id:
        lines.append(
            f"LOCKED SERIES NARRATOR: provider={snapshot.narrator_tts_provider or 'configured'} "
            f"profile={snapshot.narrator_voice_profile_id} (DO NOT override)"
        )

    outline = snapshot.outlines.get(episode_number)
    effective_bible = (
        (outline.visual_continuity_override if outline is not None else None)
        or snapshot.visual_continuity
    )
    if effective_bible is not None:
        lines.extend(
            [
                "",
                "VISUAL CONTINUITY BIBLE (AUTHORITATIVE WORLD LOCK):",
                f"- Primary Location: {effective_bible.primary_location_id} "
                f"({effective_bible.primary_location_description})",
                f"- Environment: {effective_bible.environment_type} | "
                f"Time of Day: {effective_bible.time_of_day}",
                f"- Lighting Palette: {effective_bible.lighting_palette}",
                f"- Color Grade: {effective_bible.color_grade}",
                f"- Style Anchor: {effective_bible.cinematic_style_anchor}",
            ]
        )
        if effective_bible.forbidden_visual_elements:
            lines.append(
                f"- Forbidden Visual Elements: {', '.join(effective_bible.forbidden_visual_elements)}"
            )

    lines.extend(["", "CHARACTERS:"])
    for char in snapshot.characters.values():
        alive_label = (
            "ALIVE"
            if snapshot.is_character_alive_entering_episode(char.name, episode_number)
            else f"DEAD (died in Ep {char.died_episode_num})"
        )
        lines.append(
            f"- {char.name} [{char.role.value}] | {alive_label} | visual: {char.visual_signature}"
        )

    if snapshot.active_props:
        lines.extend(["", "ACTIVE RECURRING PROPS (FROM PRIOR EPISODES — DO NOT REDECLARE):"])
        for prop in snapshot.active_props.values():
            holder_lbl = prop.holder or "none"
            lines.append(
                f"- {prop.prop_id}: {prop.description} | state={prop.state} | "
                f"loc={prop.location_id} | holder={holder_lbl}"
            )

    if snapshot.historical_clues:
        lines.extend(["", "HISTORICAL CLUES AVAILABLE FOR PAYOFF:"])
        for clue in snapshot.historical_clues.values():
            status_lbl = "PAID_OFF" if clue.paid_off else "OPEN"
            lines.append(
                f"- {clue.clue_key} [{status_lbl}] (setup Ep {clue.setup_episode_num} "
                f"scene {clue.setup_scene_index}): {clue.source}"
            )

    lines.append("")
    lines.append("CANONICAL FACTS & EPISTEMIC MATRIX (WHO KNOWS WHAT ENTERING THIS EPISODE):")
    for fact in snapshot.facts.values():
        knowers = []
        for cname in snapshot.characters:
            st = snapshot.get_character_knowledge(
                cname, fact.fact_key, as_of_episode=episode_number - 1
            )
            if st != EpistemicState.UNAWARE:
                knowers.append(f"{cname}={st.value}")
        knower_str = ", ".join(knowers) if knowers else "NOBODY YET"
        lines.append(f"- {fact.fact_key}: {fact.summary} | known_by: [{knower_str}]")

    if outline is not None:
        lines.extend(
            [
                "",
                f"EPISODE {episode_number} OUTLINE (target ~{outline.target_duration_sec}s):",
                f"Title: {outline.title}",
                f"Synopsis: {outline.synopsis}",
                f"Hook Premise: {outline.hook_premise}",
                f"Cliffhanger: {outline.cliffhanger_hook}",
            ]
        )

    return "\n".join(lines)


def _build_continuity_revision_prompt(
    *,
    base_prompt: str,
    previous_draft: EpisodeScriptDraft,
    violations: tuple[ContinuityViolation, ...],
) -> str:
    bullet_lines = [
        f"- [{v.code}] (scene={v.scene_index}): {v.message} -> FIX: {v.repair_hint}"
        for v in violations
    ]
    return (
        "Your previous EpisodeScriptDraft failed deterministic continuity validation.\n"
        "Fix EVERY violation below without introducing new epistemic leaks, causal gaps, "
        "location/lighting drift, or cliches:\n"
        + "\n".join(bullet_lines)
        + "\n\nPrevious draft JSON:\n"
        + previous_draft.model_dump_json()
        + "\n\nOriginal Story Bible brief:\n"
        + base_prompt
        + "\n\nReturn ONLY a corrected EpisodeScriptDraft JSON."
    )


def _resolve_locked_voice_id(snapshot: StoryBibleSnapshot, draft: EpisodeScriptDraft) -> str:
    """Enforce series-level narrator lock so the LLM cannot silently change voice_id."""
    if snapshot.narrator_voice_profile_id and snapshot.narrator_voice_profile_id.strip():
        return snapshot.narrator_voice_profile_id.strip()
    return draft.voice_id.strip()


def _is_voice_compatible_with_provider(voice_id: str, tts_provider: str) -> bool:
    """Avoid injecting legacy Kokoro/Piper character voice defaults into VoiceStudio packages."""
    norm_provider = tts_provider.strip().lower()
    lowered_vid = voice_id.strip().lower()
    if not lowered_vid:
        return False
    if norm_provider in {"voicestudio", "local_voicestudio_tts"}:
        return not lowered_vid.startswith(("kokoro_", "piper_"))
    return True


def _build_character_voices(
    *,
    snapshot: StoryBibleSnapshot,
    draft: EpisodeScriptDraft,
    narrator_cfg: NarratorVoiceConfig,
) -> dict[str, NarratorVoiceConfig]:
    """Compile distinct character voice configs for speaking characters when compatible."""
    speaking_names = {
        b.speaker.strip() for b in draft.beats if b.speaker.strip().upper() != "NARRATOR"
    }
    character_voices: dict[str, NarratorVoiceConfig] = {}
    for cname in sorted(speaking_names):
        char = snapshot.characters.get(cname)
        if char is None:
            continue
        c_vid = char.voice_id.strip()
        if not c_vid or c_vid == narrator_cfg.voice_profile_id:
            continue
        if not _is_voice_compatible_with_provider(c_vid, narrator_cfg.tts_provider):
            continue
        character_voices[cname] = NarratorVoiceConfig(
            tts_provider=narrator_cfg.tts_provider,
            tts_model=narrator_cfg.tts_model,
            voice_profile_id=c_vid,
            voice_seed=narrator_cfg.voice_seed,
            voice_instructions="",
        )
    return character_voices


def compile_production_package(
    *,
    snapshot: StoryBibleSnapshot,
    draft: EpisodeScriptDraft,
    subtitle_margin_v: int = 440,
    emit_v2: bool | None = None,
) -> ProductionPackage:
    """Compile a validated EpisodeScriptDraft into ProductionPackageV1 or ProductionPackageV2."""
    locked_voice_id = _resolve_locked_voice_id(snapshot, draft)
    ep_outline = snapshot.outlines.get(draft.episode_number)
    active_bible = (
        draft.visual_continuity_override
        or (ep_outline.visual_continuity_override if ep_outline is not None else None)
        or snapshot.visual_continuity
    )
    has_narrator_config = bool(
        (snapshot.narrator_voice_profile_id and snapshot.narrator_voice_profile_id.strip())
        or (snapshot.narrator_tts_provider and snapshot.narrator_tts_provider.strip())
        or (snapshot.narrator_tts_model and snapshot.narrator_tts_model.strip())
        or snapshot.voice_seed is not None
        or snapshot.voice_instructions.strip()
    )
    has_duration_config = (
        snapshot.max_film_duration_sec != MAX_FILM_DURATION_SEC
        or draft.target_duration_sec != 60
        or (ep_outline is not None and ep_outline.target_duration_sec != 60)
    )
    should_emit_v2 = (
        bool(emit_v2)
        if emit_v2 is not None
        else (active_bible is not None or has_narrator_config or has_duration_config)
    )

    if not should_emit_v2:
        v1_scenes: list[SceneDirective] = []
        for beat in draft.beats:
            signatures = [
                f"{cname} ({snapshot.characters[cname].visual_signature})"
                for cname in beat.characters_present
                if cname in snapshot.characters
            ]
            enriched_visual = beat.visual_prompt
            if signatures:
                cue = "; ".join(signatures)
                enriched_visual = f"{beat.visual_prompt} | Consistency cues: {cue}"[:1200]

            v1_scenes.append(
                SceneDirective(
                    scene_index=beat.scene_index,
                    narration_text=beat.narration_text,
                    visual_prompt=enriched_visual,
                    camera_motion=beat.camera_motion,
                    transition_in=beat.transition_in,
                    min_duration_sec=beat.target_duration_sec,
                )
            )
        return ProductionPackageV1(
            workspace_id=snapshot.workspace_id,
            channel_id=snapshot.channel_id,
            engine_type="FICTION",
            source_reference_id=f"{snapshot.series_slug}:ep-{draft.episode_number:03d}",
            hook_text=draft.hook_line,
            scenes=tuple(v1_scenes),
            audio_mix=AudioMixDirective(
                voice_id=locked_voice_id,
                bgm_mood=draft.bgm_mood,
                target_lufs=-14.0,
                subtitle_margin_v=max(420, subtitle_margin_v),
            ),
            publish_metadata=PublishMetadata(
                title=draft.publish_title,
                description=draft.publish_description,
                tags=draft.publish_tags,
                contains_synthetic_media=True,
            ),
        )

    # Seed prop ledger with cross-episode hydrated props, then add newly introduced props
    prop_ledger: dict[str, PropRecord] = {
        pid: PropRecord(
            prop_id=hp.prop_id,
            description=hp.description,
            location_id=hp.location_id,
            state=hp.state,
            holder=hp.holder,
            introduced_scene_index=hp.introduced_scene_index,
            last_changed_scene_index=hp.last_changed_scene_index,
            last_change_reason=hp.last_change_reason,
        )
        for pid, hp in snapshot.active_props.items()
    }
    for init_prop in draft.initial_props:
        prop_ledger.setdefault(init_prop.prop_id, init_prop)

    resolved_bible: VisualContinuitySpec | None = None
    cur_loc = ""
    cur_loc_desc = ""
    cur_env: EnvironmentType | None = None
    cur_time: TimeOfDay | None = None

    if active_bible is not None:
        cur_loc = active_bible.primary_location_id
        cur_loc_desc = active_bible.primary_location_description
        cur_env = active_bible.environment_type
        cur_time = active_bible.time_of_day
        merged_char_sigs = {
            **{c.name: c.visual_signature for c in snapshot.characters.values()},
            **active_bible.character_visual_signatures,
        }
        merged_prop_descs = {
            **{pid: p.description for pid, p in prop_ledger.items()},
            **active_bible.recurring_prop_descriptions,
        }
        resolved_bible = active_bible.model_copy(
            update={
                "character_visual_signatures": merged_char_sigs,
                "recurring_prop_descriptions": merged_prop_descs,
            }
        )

    v2_scenes: list[SceneDirectiveV2] = []
    for beat in draft.beats:
        if beat.location_id.strip():
            cur_loc = beat.location_id.strip()
        if beat.location_description.strip():
            cur_loc_desc = beat.location_description.strip()
        if beat.environment_type is not None:
            cur_env = beat.environment_type
        if beat.time_of_day is not None:
            cur_time = beat.time_of_day

        if not beat.is_flashback:
            for pchange in beat.prop_changes:
                if pchange.prop_id in prop_ledger:
                    existing_p = prop_ledger[pchange.prop_id]
                    prop_ledger[pchange.prop_id] = existing_p.model_copy(
                        update={
                            "state": pchange.new_state,
                            "location_id": pchange.new_location_id or existing_p.location_id,
                            "holder": (
                                pchange.new_holder
                                if pchange.new_holder is not None
                                else existing_p.holder
                            ),
                        }
                    )

        continuity_meta: SceneContinuityMetadata | None = None
        if cur_loc and cur_env is not None and cur_time is not None:
            scene_props = tuple(
                PropStateSnapshot(
                    prop_id=p.prop_id,
                    description=p.description,
                    location_id=p.location_id,
                    state=p.state,
                    holder=p.holder,
                )
                for p in prop_ledger.values()
                if p.location_id == cur_loc or p.holder in beat.characters_present
            )
            ref_assets = resolved_bible.reference_asset_ids if resolved_bible is not None else ()
            continuity_meta = SceneContinuityMetadata(
                location_id=cur_loc,
                location_description=cur_loc_desc,
                environment_type=cur_env,
                time_of_day=cur_time,
                lighting_override=beat.lighting_override,
                characters_present=beat.characters_present,
                prop_states=scene_props,
                transition_reason=beat.transition_reason,
                reference_scene_index=(
                    0 if beat.scene_index > 0 and not beat.transition_reason else None
                ),
                reference_asset_ids=ref_assets,
            )

        visual_prompt_text = beat.visual_prompt
        if resolved_bible is None:
            signatures = [
                f"{cname} ({snapshot.characters[cname].visual_signature})"
                for cname in beat.characters_present
                if cname in snapshot.characters
            ]
            if signatures:
                visual_prompt_text = (
                    f"{beat.visual_prompt} | Consistency cues: {'; '.join(signatures)}"[:1200]
                )

        v2_scenes.append(
            SceneDirectiveV2(
                scene_index=beat.scene_index,
                speaker=beat.speaker,
                narration_text=beat.narration_text,
                visual_prompt=visual_prompt_text,
                camera_motion=beat.camera_motion,
                transition_in=beat.transition_in,
                min_duration_sec=beat.target_duration_sec,
                continuity=continuity_meta,
            )
        )

    max_dur = min(MAX_FILM_DURATION_SEC, snapshot.max_film_duration_sec)
    target_dur = min(max_dur, draft.target_duration_sec)
    narrator_cfg = NarratorVoiceConfig(
        tts_provider=(snapshot.narrator_tts_provider or "configured").strip(),
        tts_model=(snapshot.narrator_tts_model or "").strip(),
        voice_profile_id=locked_voice_id,
        voice_seed=snapshot.voice_seed,
        voice_instructions=snapshot.voice_instructions,
    )
    character_voices = _build_character_voices(
        snapshot=snapshot,
        draft=draft,
        narrator_cfg=narrator_cfg,
    )
    return ProductionPackageV2(
        workspace_id=snapshot.workspace_id,
        channel_id=snapshot.channel_id,
        engine_type="FICTION",
        source_reference_id=f"{snapshot.series_slug}:ep-{draft.episode_number:03d}",
        hook_text=draft.hook_line,
        scenes=tuple(v2_scenes),
        audio_mix=AudioMixDirective(
            voice_id=locked_voice_id,
            bgm_mood=draft.bgm_mood,
            target_lufs=-14.0,
            subtitle_margin_v=max(420, subtitle_margin_v),
        ),
        narrator=narrator_cfg,
        character_voices=character_voices,
        visual_continuity=resolved_bible,
        target_duration_sec=target_dur,
        max_film_duration_sec=max_dur,
        publish_metadata=PublishMetadata(
            title=draft.publish_title,
            description=draft.publish_description,
            tags=draft.publish_tags,
            contains_synthetic_media=True,
        ),
    )


class FictionEngine:
    """Content Plane engine for serialized causal thrillers with relational memory."""

    def __init__(
        self,
        *,
        llm: StructuredLLMGeneratorPort,
        repository: StoryBibleRepositoryPort,
        validator: DeterministicContinuityValidator | None = None,
        critic: NarrativeContinuityCritic | None = None,
        visual_director: VisualDirector | None = None,
        max_revisions: int = MAX_SCRIPT_REVISIONS,
    ) -> None:
        if max_revisions < 0 or max_revisions > 5:
            msg = "max_revisions must be between 0 and 5."
            raise ValueError(msg)
        self._llm = llm
        self._repo = repository
        self._validator = validator
        self._critic = critic
        self._visual_director = visual_director
        self._max_revisions = max_revisions

    @property
    def visual_director(self) -> VisualDirector | None:
        """Return the injected VisualDirector, if configured."""
        return self._visual_director

    def plan_season_arc(
        self,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        profile_name: str,
        concept_seed: str,
        num_episodes: int = 10,
        use_cache: bool = True,
    ) -> tuple[uuid.UUID, SeasonArcPlan, Decimal]:
        """Generate and persist a structured N-episode serialized thriller season arc."""
        if num_episodes < 1 or num_episodes > 30:
            msg = "num_episodes must be between 1 and 30."
            raise ValueError(msg)

        system_prompt = (
            "You are a showrunner designing a tight serialized psychological thriller for "
            "vertical short-form films (up to 300 seconds maximum per episode). "
            "Every character needs a distinct visual_signature. Every hidden secret must be "
            "tracked in initial_facts and initial_knowledge. Return strict SeasonArcPlan JSON."
        )
        user_prompt = (
            f"Create a {num_episodes}-episode serialized psychological thriller arc.\n"
            f"Concept seed: {concept_seed}\n"
            "Ensure episodes are numbered 1..N with escalating causal reveals and sharp hooks."
        )
        res = self._llm.generate_structured(
            workspace_id=workspace_id,
            production_run_id=production_run_id,
            profile_name=profile_name,
            response_model=SeasonArcPlan,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            use_cache=use_cache,
        )
        series_id = self._repo.create_series_from_arc(
            workspace_id=workspace_id,
            channel_id=channel_id,
            arc=res.parsed,
        )
        with bind_log_context(
            workspace_id=workspace_id,
            production_run_id=production_run_id,
        ):
            logger.info(
                "fiction_season_planned",
                series_id=str(series_id),
                series_slug=res.parsed.series_slug,
                num_episodes=len(res.parsed.episodes),
                total_cost_usd=str(res.total_cost_usd),
            )
        return series_id, res.parsed, res.total_cost_usd

    def generate_episode_package(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        episode_number: int,
        production_run_id: uuid.UUID | None,
        profile_name: str,
        target_duration_sec: int | None = None,
        enable_llm_critic: bool = False,
        use_cache: bool = True,
    ) -> FictionEpisodeResult:
        """Draft, continuity-validate, direct shots (V2), commit Story Bible, and emit package."""
        if episode_number < 1:
            msg = "episode_number must be >= 1."
            raise ValueError(msg)

        snapshot = self._repo.load_snapshot(
            workspace_id=workspace_id,
            series_id=series_id,
            up_to_episode=episode_number - 1,
        )
        outline = snapshot.outlines.get(episode_number)
        max_dur = min(MAX_FILM_DURATION_SEC, snapshot.max_film_duration_sec)
        resolved_target = (
            target_duration_sec
            if target_duration_sec is not None
            else (outline.target_duration_sec if outline is not None else 60)
        )
        if resolved_target > max_dur:
            msg = (
                f"Requested target_duration_sec ({resolved_target}s) exceeds series "
                f"max_film_duration_sec ({max_dur}s)."
            )
            raise ValidationGateError(msg)

        use_duration_validator = (
            target_duration_sec is not None
            or snapshot.visual_continuity is not None
            or (outline is not None and outline.target_duration_sec != 60)
        )
        validator = self._validator or (
            DeterministicContinuityValidator(
                ValidatorConfig.for_target_duration(
                    resolved_target,
                    max_duration_sec=max_dur,
                    strict_causal_validation=snapshot.visual_continuity is not None,
                )
            )
            if use_duration_validator
            else DeterministicContinuityValidator()
        )

        base_prompt = _format_story_bible_context(snapshot, episode_number)
        system_prompt = _build_episode_system_prompt(
            target_duration_sec=resolved_target,
            max_duration_sec=max_dur,
        )

        current_prompt = base_prompt
        total_cost = _ZERO_USD
        last_report: ContinuityReport | None = None

        for revision_idx in range(self._max_revisions + 1):
            gen = self._llm.generate_structured(
                workspace_id=workspace_id,
                production_run_id=production_run_id,
                profile_name=profile_name,
                response_model=EpisodeScriptDraft,
                system_prompt=system_prompt,
                user_prompt=current_prompt,
                use_cache=use_cache and revision_idx == 0,
            )
            total_cost += gen.total_cost_usd
            draft = gen.parsed
            updates: dict[str, object] = {}
            if draft.episode_number != episode_number:
                updates["episode_number"] = episode_number
            if draft.target_duration_sec != resolved_target:
                updates["target_duration_sec"] = resolved_target
            if snapshot.narrator_voice_profile_id:
                updates["voice_id"] = snapshot.narrator_voice_profile_id
            if updates:
                draft = draft.model_copy(update=updates)

            report = validator.validate(snapshot=snapshot, draft=draft)

            if report.passed and enable_llm_critic and self._critic is not None:
                verdict = self._critic.review(
                    workspace_id=workspace_id,
                    production_run_id=production_run_id,
                    snapshot=snapshot,
                    draft=draft,
                )
                merged_violations = (*report.violations, *verdict.issues)
                report = report.model_copy(
                    update={
                        "passed": verdict.passed
                        and not any(v.severity == "ERROR" for v in merged_violations),
                        "violations": merged_violations,
                        "llm_critic_used": True,
                    }
                )

            last_report = report
            if report.passed:
                package = compile_production_package(snapshot=snapshot, draft=draft)
                if isinstance(package, ProductionPackageV2) and self._visual_director is not None:
                    vd_result = self._visual_director.direct_episode(
                        workspace_id=workspace_id,
                        production_run_id=production_run_id,
                        profile_name=profile_name,
                        snapshot=snapshot,
                        draft=draft,
                        package=package,
                        use_cache=use_cache,
                    )
                    total_cost += vd_result.total_cost_usd
                    enriched_payload = package.model_dump(mode="python")
                    enriched_payload["shot_plan_batch"] = vd_result.shot_plan_batch
                    package = ProductionPackageV2.model_validate(enriched_payload)

                package_sha = package.canonical_sha256()
                self._repo.commit_episode_mutations(
                    workspace_id=workspace_id,
                    series_id=series_id,
                    draft=draft,
                    production_package_sha256=package_sha,
                    production_package=package,
                )
                with bind_log_context(
                    workspace_id=workspace_id,
                    production_run_id=production_run_id,
                ):
                    logger.info(
                        "fiction_episode_packaged",
                        series_id=str(series_id),
                        episode_number=episode_number,
                        package_schema_version=package.schema_version,
                        has_shot_plan_batch=(
                            isinstance(package, ProductionPackageV2)
                            and package.shot_plan_batch is not None
                        ),
                        target_duration_sec=resolved_target,
                        revisions_used=revision_idx,
                        package_sha256=package_sha,
                        total_cost_usd=str(total_cost),
                    )
                return FictionEpisodeResult(
                    series_id=series_id,
                    episode_number=episode_number,
                    production_package=package,
                    production_package_sha256=package_sha,
                    draft=draft,
                    continuity_report=report,
                    revisions_used=revision_idx,
                    total_cost_usd=total_cost,
                )

            with bind_log_context(
                workspace_id=workspace_id,
                production_run_id=production_run_id,
            ):
                logger.warning(
                    "fiction_episode_continuity_failed",
                    series_id=str(series_id),
                    episode_number=episode_number,
                    revision_idx=revision_idx,
                    violation_codes=[v.code for v in report.violations],
                )

            if revision_idx < self._max_revisions:
                current_prompt = _build_continuity_revision_prompt(
                    base_prompt=base_prompt,
                    previous_draft=draft,
                    violations=report.violations,
                )

        codes = [v.code for v in (last_report.violations if last_report else ())]
        msg = (
            f"Episode {episode_number} failed continuity validation after "
            f"{self._max_revisions + 1} attempts: {codes}"
        )
        raise ValidationGateError(
            msg,
            context={
                "series_id": str(series_id),
                "episode_number": episode_number,
                "violation_codes": codes,
            },
        )
