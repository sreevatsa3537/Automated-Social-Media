"""FictionEngine orchestrator: season arc planning, epistemic-validated scripting, and packaging."""

from __future__ import annotations

import uuid
from decimal import Decimal

from media_platform.contracts.production_package import (
    AudioMixDirective,
    ProductionPackageV1,
    PublishMetadata,
    SceneDirective,
)
from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.fiction import EpistemicState
from media_platform.engines.fiction.continuity import (
    DeterministicContinuityValidator,
    NarrativeContinuityCritic,
)
from media_platform.engines.fiction.schemas import (
    ContinuityReport,
    ContinuityViolation,
    EpisodeScriptDraft,
    FictionEpisodeResult,
    SeasonArcPlan,
    StoryBibleSnapshot,
)
from media_platform.engines.fiction.story_bible import StoryBibleRepositoryPort
from media_platform.ports.llm import StructuredLLMGeneratorPort

logger = get_logger(__name__)

MAX_SCRIPT_REVISIONS = 2  # Hard cap per Risk Register R-03
_ZERO_USD = Decimal("0.000000")


def _format_story_bible_context(snapshot: StoryBibleSnapshot, episode_number: int) -> str:
    """Render a compact, structured Story Bible prompt block including the epistemic matrix."""
    lines = [
        f"SERIES: {snapshot.series_title} (slug={snapshot.series_slug})",
        f"PREMISE: {snapshot.premise}",
        f"TONE GUIDE: {snapshot.tone_guide}",
        f"TARGET EPISODE: {episode_number} of {snapshot.total_planned_episodes}",
        "",
        "CHARACTERS:",
    ]
    for char in snapshot.characters.values():
        alive_label = (
            "ALIVE"
            if snapshot.is_character_alive_entering_episode(char.name, episode_number)
            else f"DEAD (died in Ep {char.died_episode_num})"
        )
        lines.append(
            f"- {char.name} [{char.role.value}] | {alive_label} | visual: {char.visual_signature}"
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

    outline = snapshot.outlines.get(episode_number)
    if outline is not None:
        lines.extend(
            [
                "",
                f"EPISODE {episode_number} OUTLINE:",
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
        "Fix EVERY violation below without introducing new epistemic leaks or cliches:\n"
        + "\n".join(bullet_lines)
        + "\n\nPrevious draft JSON:\n"
        + previous_draft.model_dump_json()
        + "\n\nOriginal Story Bible brief:\n"
        + base_prompt
        + "\n\nReturn ONLY a corrected EpisodeScriptDraft JSON."
    )


def compile_production_package(
    *,
    snapshot: StoryBibleSnapshot,
    draft: EpisodeScriptDraft,
    subtitle_margin_v: int = 440,
) -> ProductionPackageV1:
    """Compile a validated EpisodeScriptDraft into an engine-agnostic ProductionPackageV1."""
    scenes: list[SceneDirective] = []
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

        scenes.append(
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
        scenes=tuple(scenes),
        audio_mix=AudioMixDirective(
            voice_id=draft.voice_id,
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


class FictionEngine:
    """Content Plane engine for serialized psychological thrillers with relational memory."""

    def __init__(
        self,
        *,
        llm: StructuredLLMGeneratorPort,
        repository: StoryBibleRepositoryPort,
        validator: DeterministicContinuityValidator | None = None,
        critic: NarrativeContinuityCritic | None = None,
        max_revisions: int = MAX_SCRIPT_REVISIONS,
    ) -> None:
        if max_revisions < 0 or max_revisions > 5:
            msg = "max_revisions must be between 0 and 5."
            raise ValueError(msg)
        self._llm = llm
        self._repo = repository
        self._validator = validator or DeterministicContinuityValidator()
        self._critic = critic
        self._max_revisions = max_revisions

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
        """Generate and persist a structured N-episode psychological thriller season arc."""
        if num_episodes < 1 or num_episodes > 30:
            msg = "num_episodes must be between 1 and 30."
            raise ValueError(msg)

        system_prompt = (
            "You are a showrunner designing a tight serialized psychological thriller for "
            "vertical short-form video (YouTube Shorts & Instagram Reels). "
            "Every character needs a distinct visual_signature. Every hidden secret must be "
            "tracked in initial_facts and initial_knowledge. Return strict SeasonArcPlan JSON."
        )
        user_prompt = (
            f"Create a {num_episodes}-episode serialized psychological thriller arc.\n"
            f"Concept seed: {concept_seed}\n"
            "Ensure episodes are numbered 1..N with escalating epistemic reveals and sharp hooks."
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
                num_episodes=len(res.parsed.episode_outlines),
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
        enable_llm_critic: bool = False,
        use_cache: bool = True,
    ) -> FictionEpisodeResult:
        """Draft, continuity-validate, revise (bounded), commit Story Bible, and emit package."""
        if episode_number < 1:
            msg = "episode_number must be >= 1."
            raise ValueError(msg)

        snapshot = self._repo.load_snapshot(
            workspace_id=workspace_id,
            series_id=series_id,
            up_to_episode=episode_number - 1,
        )
        base_prompt = _format_story_bible_context(snapshot, episode_number)
        system_prompt = (
            "You are writing a high-retention 45-second vertical psychological thriller Short. "
            "Respect the Story Bible epistemic matrix strictly: NO character may reference a "
            "secret fact unless they already know/suspect it or learn it via an EpistemicMutation "
            "at or before that beat. Zero AI thriller cliches. Return strict EpisodeScriptDraft JSON."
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
            if draft.episode_number != episode_number:
                draft = draft.model_copy(update={"episode_number": episode_number})

            report = self._validator.validate(snapshot=snapshot, draft=draft)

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
                package_sha = package.canonical_sha256()
                self._repo.commit_episode_mutations(
                    workspace_id=workspace_id,
                    series_id=series_id,
                    draft=draft,
                    production_package_sha256=package_sha,
                )
                with bind_log_context(
                    workspace_id=workspace_id,
                    production_run_id=production_run_id,
                ):
                    logger.info(
                        "fiction_episode_packaged",
                        series_id=str(series_id),
                        episode_number=episode_number,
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
