"""Relational Story Bible repository port with PostgreSQL 16 and zero-DB in-memory backends."""

from __future__ import annotations

import hmac
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.contracts.production_package import (
    ProductionPackage,
    VisualContinuitySpec,
    parse_production_package,
)
from media_platform.core.constants import MAX_FILM_DURATION_SEC
from media_platform.core.errors import ValidationGateError
from media_platform.db.models.fiction import (
    CharacterKnowledgeState,
    CharacterRole,
    EpisodeStatus,
    EpistemicState,
    FactCategory,
    SeriesStatus,
    StoryCharacter,
    StoryEpisode,
    StoryFact,
    StorySeries,
    StoryTimelineEvent,
)
from media_platform.db.session import session_scope
from media_platform.engines.fiction.schemas import (
    CharacterKnowledgeEntry,
    CharacterProfile,
    EpisodeOutline,
    EpisodeScriptDraft,
    HistoricalClueRecord,
    HistoricalPropState,
    SeasonArcPlan,
    StoryBibleSnapshot,
    StoryFactSpec,
    TimelineEventSpec,
)

_UNSET: Any = object()
_COMMITTED_PACKAGE_KEY = "_committed_production_package"

_PROP_DESTROYED_OR_REMOVED_MARKERS: tuple[str, ...] = (
    "destroyed",
    "shattered",
    "smashed",
    "burned",
    "incinerated",
    "melted",
    "removed permanently",
    "discarded",
    "thrown away",
    "lost permanently",
)


def is_prop_state_destroyed_or_removed(state_text: str) -> bool:
    """Return True when a prop's canonical state explicitly indicates destruction or removal."""
    norm = " ".join(state_text.strip().lower().split())
    return any(marker in norm for marker in _PROP_DESTROYED_OR_REMOVED_MARKERS)


def extract_episode_draft_from_script_json(
    raw_script: dict[str, Any] | EpisodeScriptDraft | None,
) -> EpisodeScriptDraft | None:
    """Parse `EpisodeScriptDraft` from `StoryEpisode.script_json`, stripping package envelope."""
    if raw_script is None:
        return None
    if isinstance(raw_script, EpisodeScriptDraft):
        return raw_script
    if not isinstance(raw_script, dict) or not raw_script:
        return None
    cleaned = {k: v for k, v in raw_script.items() if k != _COMMITTED_PACKAGE_KEY}
    try:
        return EpisodeScriptDraft.model_validate(cleaned)
    except ValidationError:
        return None


def extract_committed_package_from_script_json(
    raw_script: dict[str, Any] | None,
) -> ProductionPackage | None:
    """Extract the immutable committed `ProductionPackage` (V1/V2) from `script_json` if stored."""
    if not isinstance(raw_script, dict):
        return None
    raw_pkg = raw_script.get(_COMMITTED_PACKAGE_KEY)
    if not isinstance(raw_pkg, dict) or not raw_pkg:
        return None
    return parse_production_package(raw_pkg)


def _serialize_committed_script_json(
    *,
    draft: EpisodeScriptDraft,
    production_package: ProductionPackage | None,
    production_package_sha256: str,
) -> dict[str, Any]:
    payload = draft.model_dump(mode="json")
    if production_package is not None:
        actual_sha = production_package.canonical_sha256()
        if not hmac.compare_digest(actual_sha, production_package_sha256.lower()):
            msg = (
                "Committed ProductionPackage canonical_sha256 disagrees with "
                "production_package_sha256 argument."
            )
            raise ValidationGateError(
                msg,
                context={
                    "actual_sha256": actual_sha,
                    "provided_sha256": production_package_sha256.lower(),
                },
            )
        payload[_COMMITTED_PACKAGE_KEY] = production_package.model_dump(mode="json")
    return payload


def _parse_visual_continuity_dict(raw: Any) -> VisualContinuitySpec | None:
    if not isinstance(raw, dict) or not raw:
        return None
    return VisualContinuitySpec.model_validate(raw)


def _derive_character_at_episode(
    char: CharacterProfile,
    *,
    up_to_episode: int,
) -> CharacterProfile | None:
    """Project a character to the temporal boundary entering episode `max(1, up_to_episode + 1)`.

    - Excludes characters introduced strictly after `target_episode`.
    - Derives `is_alive` strictly from `died_episode_num` vs `up_to_episode` so a character
      dying in episode N is still alive when entering episode N and dead entering episode N+1.
    """
    target_episode = max(1, up_to_episode + 1)
    if char.introduced_episode_num > target_episode:
        return None

    if char.died_episode_num is not None:
        if char.died_episode_num <= up_to_episode:
            eff_alive = False
            eff_died: int | None = char.died_episode_num
        else:
            eff_alive = True
            eff_died = None
    else:
        eff_alive = char.is_alive
        eff_died = None

    if eff_alive == char.is_alive and eff_died == char.died_episode_num:
        return char
    return char.model_copy(update={"is_alive": eff_alive, "died_episode_num": eff_died})


def _extract_future_episode_new_fact_keys(
    episode_scripts: Sequence[tuple[int, dict[str, Any] | EpisodeScriptDraft | None]],
    *,
    up_to_episode: int,
) -> set[str]:
    """Collect `new_facts` keys declared by episodes strictly after `up_to_episode`."""
    future_keys: set[str] = set()
    for ep_num, raw_script in episode_scripts:
        if ep_num <= up_to_episode or raw_script is None:
            continue
        if isinstance(raw_script, EpisodeScriptDraft):
            for nf in raw_script.new_facts:
                future_keys.add(nf.fact_key)
        elif isinstance(raw_script, dict):
            raw_new_facts = raw_script.get("new_facts")
            if isinstance(raw_new_facts, list):
                for item in raw_new_facts:
                    if isinstance(item, dict) and isinstance(item.get("fact_key"), str):
                        future_keys.add(item["fact_key"])
    return future_keys


def replay_historical_episode_scripts(
    episode_scripts: Sequence[tuple[int, dict[str, Any] | EpisodeScriptDraft | None]],
) -> tuple[dict[str, HistoricalPropState], dict[str, HistoricalClueRecord]]:
    """Deterministically reconstruct recurring props and clue setups from committed scripts.

    Replays episodes strictly in ascending `episode_number` order:
    - `initial_props` register new props (never silently resetting already-tracked props).
    - Non-flashback `prop_changes` evolve state, location, holder, and destruction markers.
    - `clue_payoff_keys` mark previously set-up clues paid off before registering the beat's
      `clue_setup_keys`.
    - Legacy/V1 scripts lacking prop/clue fields replay cleanly with zero errors.
    """
    props: dict[str, HistoricalPropState] = {}
    clues: dict[str, HistoricalClueRecord] = {}

    for ep_num, raw_script in sorted(episode_scripts, key=lambda pair: pair[0]):
        draft = extract_episode_draft_from_script_json(raw_script)
        if draft is None:
            continue

        for init_prop in draft.initial_props:
            if init_prop.prop_id in props:
                continue
            props[init_prop.prop_id] = HistoricalPropState(
                prop_id=init_prop.prop_id,
                description=init_prop.description,
                location_id=init_prop.location_id,
                state=init_prop.state,
                holder=init_prop.holder,
                introduced_episode_num=ep_num,
                introduced_scene_index=init_prop.introduced_scene_index,
                last_changed_episode_num=ep_num,
                last_changed_scene_index=init_prop.introduced_scene_index,
                last_change_reason=init_prop.last_change_reason or "introduced",
                is_removed_or_destroyed=is_prop_state_destroyed_or_removed(init_prop.state),
            )

        for beat in sorted(draft.beats, key=lambda b: b.scene_index):
            if not beat.is_flashback:
                for pchange in beat.prop_changes:
                    cur = props.get(pchange.prop_id)
                    if cur is None:
                        continue
                    new_holder = (
                        pchange.new_holder if pchange.new_holder is not None else cur.holder
                    )
                    props[pchange.prop_id] = cur.model_copy(
                        update={
                            "state": pchange.new_state,
                            "location_id": pchange.new_location_id or cur.location_id,
                            "holder": new_holder,
                            "last_changed_episode_num": ep_num,
                            "last_changed_scene_index": beat.scene_index,
                            "last_change_reason": pchange.reason.strip(),
                            "is_removed_or_destroyed": is_prop_state_destroyed_or_removed(
                                pchange.new_state
                            ),
                        }
                    )

            for payoff_key in beat.clue_payoff_keys:
                existing_clue = clues.get(payoff_key)
                if existing_clue is not None and not existing_clue.paid_off:
                    clues[payoff_key] = existing_clue.model_copy(
                        update={
                            "paid_off": True,
                            "paid_off_episode_num": ep_num,
                            "paid_off_scene_index": beat.scene_index,
                        }
                    )

            for setup_key in beat.clue_setup_keys:
                if setup_key not in clues:
                    source_desc = (
                        beat.information_revealed.strip()
                        or beat.action.strip()
                        or f"Episode {ep_num} scene {beat.scene_index}"
                    )
                    clues[setup_key] = HistoricalClueRecord(
                        clue_key=setup_key,
                        setup_episode_num=ep_num,
                        setup_scene_index=beat.scene_index,
                        source=source_desc[:300],
                    )

    return props, clues


class StoryBibleRepositoryPort(Protocol):
    """Persistence contract for loading Story Bible snapshots and committing episode mutations."""

    def create_series_from_arc(
        self,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
        arc: SeasonArcPlan,
    ) -> uuid.UUID:
        """Persist a new series, its cast, narrator/visual settings, facts, and outlines."""
        ...

    def load_snapshot(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        up_to_episode: int,
    ) -> StoryBibleSnapshot:
        """Load immutable Story Bible state valid prior to scripting episode `up_to_episode + 1`."""
        ...

    def update_series_production_settings(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        narrator_tts_provider: str | None = _UNSET,
        narrator_tts_model: str | None = _UNSET,
        narrator_voice_profile_id: str | None = _UNSET,
        voice_seed: int | None = _UNSET,
        voice_instructions: str = _UNSET,
        visual_continuity: VisualContinuitySpec | None = _UNSET,
        max_film_duration_sec: int = _UNSET,
    ) -> None:
        """Persist updated narrator lock, visual continuity bible, or duration cap on a series."""
        ...

    def commit_episode_mutations(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        draft: EpisodeScriptDraft,
        production_package_sha256: str,
        production_package: ProductionPackage | None = None,
    ) -> None:
        """Atomically persist validated script, committed package, facts, knowledge & timeline."""
        ...


@dataclass
class _InMemorySeriesState:
    workspace_id: uuid.UUID
    channel_id: uuid.UUID
    series_id: uuid.UUID
    slug: str
    title: str
    premise: str
    tone_guide: str
    total_planned_episodes: int
    narrator_tts_provider: str | None = None
    narrator_tts_model: str | None = None
    narrator_voice_profile_id: str | None = None
    voice_seed: int | None = None
    voice_instructions: str = ""
    visual_continuity: VisualContinuitySpec | None = None
    max_film_duration_sec: int = MAX_FILM_DURATION_SEC
    characters: dict[str, CharacterProfile] = field(default_factory=dict)
    facts: dict[str, StoryFactSpec] = field(default_factory=dict)
    knowledge_history: list[CharacterKnowledgeEntry] = field(default_factory=list)
    outlines: dict[int, EpisodeOutline] = field(default_factory=dict)
    timeline_events: list[TimelineEventSpec] = field(default_factory=list)
    episode_packages: dict[int, str] = field(default_factory=dict)
    episode_drafts: dict[int, EpisodeScriptDraft] = field(default_factory=dict)
    episode_committed_packages: dict[int, ProductionPackage] = field(default_factory=dict)


class InMemoryStoryBibleRepository:
    """Zero-DB Story Bible repository mirroring PostgreSQL persistence semantics exactly."""

    def __init__(self) -> None:
        self._series: dict[tuple[uuid.UUID, uuid.UUID], _InMemorySeriesState] = {}

    def create_series_from_arc(
        self,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
        arc: SeasonArcPlan,
    ) -> uuid.UUID:
        series_id = uuid.uuid4()
        state = _InMemorySeriesState(
            workspace_id=workspace_id,
            channel_id=channel_id,
            series_id=series_id,
            slug=arc.series_slug,
            title=arc.series_title,
            premise=arc.premise,
            tone_guide=arc.tone_guide,
            total_planned_episodes=len(arc.episodes),
            narrator_tts_provider=arc.narrator_tts_provider,
            narrator_tts_model=arc.narrator_tts_model,
            narrator_voice_profile_id=arc.narrator_voice_profile_id,
            voice_seed=arc.voice_seed,
            voice_instructions=arc.voice_instructions,
            visual_continuity=arc.visual_continuity,
            max_film_duration_sec=arc.max_film_duration_sec,
            characters={c.name: c for c in arc.characters},
            facts={f.fact_key: f for f in arc.initial_facts},
            knowledge_history=list(arc.initial_knowledge),
            outlines={ep.episode_number: ep for ep in arc.episodes},
        )
        self._series[(workspace_id, series_id)] = state
        return series_id

    def update_series_production_settings(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        narrator_tts_provider: str | None = _UNSET,
        narrator_tts_model: str | None = _UNSET,
        narrator_voice_profile_id: str | None = _UNSET,
        voice_seed: int | None = _UNSET,
        voice_instructions: str = _UNSET,
        visual_continuity: VisualContinuitySpec | None = _UNSET,
        max_film_duration_sec: int = _UNSET,
    ) -> None:
        state = self._series.get((workspace_id, series_id))
        if state is None:
            msg = f"StorySeries not found: {series_id} in workspace {workspace_id}"
            raise LookupError(msg)
        if max_film_duration_sec is not _UNSET:
            if max_film_duration_sec < 1 or max_film_duration_sec > MAX_FILM_DURATION_SEC:
                msg = (
                    f"max_film_duration_sec must be in 1..{MAX_FILM_DURATION_SEC}, "
                    f"got {max_film_duration_sec}."
                )
                raise ValidationGateError(msg)
            state.max_film_duration_sec = max_film_duration_sec
        if voice_seed is not _UNSET:
            if voice_seed is not None and voice_seed < 0:
                msg = f"voice_seed must be >= 0, got {voice_seed}."
                raise ValidationGateError(msg)
            state.voice_seed = voice_seed
        if narrator_tts_provider is not _UNSET:
            state.narrator_tts_provider = narrator_tts_provider
        if narrator_tts_model is not _UNSET:
            state.narrator_tts_model = narrator_tts_model
        if narrator_voice_profile_id is not _UNSET:
            state.narrator_voice_profile_id = narrator_voice_profile_id
        if voice_instructions is not _UNSET:
            state.voice_instructions = voice_instructions
        if visual_continuity is not _UNSET:
            state.visual_continuity = visual_continuity

    def load_snapshot(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        up_to_episode: int,
    ) -> StoryBibleSnapshot:
        state = self._series.get((workspace_id, series_id))
        if state is None:
            msg = f"StorySeries not found: {series_id} in workspace {workspace_id}"
            raise LookupError(msg)

        visible_characters: dict[str, CharacterProfile] = {}
        for name, char in state.characters.items():
            projected = _derive_character_at_episode(char, up_to_episode=up_to_episode)
            if projected is not None:
                visible_characters[name] = projected

        all_scripts: list[tuple[int, dict[str, Any] | EpisodeScriptDraft | None]] = [
            (ep_num, draft) for ep_num, draft in sorted(state.episode_drafts.items())
        ]
        future_fact_keys = _extract_future_episode_new_fact_keys(
            all_scripts, up_to_episode=up_to_episode
        )
        fact_cutoff = 1 if up_to_episode <= 0 else up_to_episode
        visible_facts = {
            k: f
            for k, f in state.facts.items()
            if f.introduced_episode_num <= fact_cutoff and k not in future_fact_keys
        }
        visible_knowledge = tuple(
            sorted(
                (
                    e
                    for e in state.knowledge_history
                    if e.learned_in_episode_num <= max(0, up_to_episode)
                    and e.character_name in visible_characters
                    and e.fact_key in visible_facts
                ),
                key=lambda e: (e.learned_in_episode_num, e.character_name, e.fact_key),
            )
        )
        visible_timeline = tuple(
            sorted(
                (ev for ev in state.timeline_events if ev.episode_number <= up_to_episode),
                key=lambda ev: (ev.episode_number, ev.sequence_order),
            )
        )
        historical_scripts = [
            (ep_num, draft) for ep_num, draft in all_scripts if ep_num <= up_to_episode
        ]
        active_props, historical_clues = replay_historical_episode_scripts(historical_scripts)

        return StoryBibleSnapshot(
            workspace_id=state.workspace_id,
            channel_id=state.channel_id,
            series_id=state.series_id,
            series_slug=state.slug,
            series_title=state.title,
            premise=state.premise,
            tone_guide=state.tone_guide,
            total_planned_episodes=state.total_planned_episodes,
            as_of_episode=up_to_episode,
            characters=visible_characters,
            facts=visible_facts,
            knowledge_history=visible_knowledge,
            outlines=dict(state.outlines),
            timeline_events=visible_timeline,
            active_props=active_props,
            historical_clues=historical_clues,
            narrator_tts_provider=state.narrator_tts_provider,
            narrator_tts_model=state.narrator_tts_model,
            narrator_voice_profile_id=state.narrator_voice_profile_id,
            voice_seed=state.voice_seed,
            voice_instructions=state.voice_instructions,
            visual_continuity=state.visual_continuity,
            max_film_duration_sec=state.max_film_duration_sec,
        )

    def commit_episode_mutations(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        draft: EpisodeScriptDraft,
        production_package_sha256: str,
        production_package: ProductionPackage | None = None,
    ) -> None:
        state = self._series.get((workspace_id, series_id))
        if state is None:
            msg = f"StorySeries not found: {series_id} in workspace {workspace_id}"
            raise LookupError(msg)

        if production_package is not None:
            actual_sha = production_package.canonical_sha256()
            if not hmac.compare_digest(actual_sha, production_package_sha256.lower()):
                msg = (
                    "Committed ProductionPackage canonical_sha256 disagrees with "
                    "production_package_sha256 argument."
                )
                raise ValidationGateError(msg)

        for new_fact in draft.new_facts:
            if new_fact.fact_key in state.facts:
                msg = f"Duplicate fact_key '{new_fact.fact_key}' already exists in Story Bible."
                raise ValidationGateError(msg)
            state.facts[new_fact.fact_key] = new_fact.model_copy(
                update={"introduced_episode_num": draft.episode_number}
            )

        for mut in draft.epistemic_mutations:
            if mut.character_name not in state.characters:
                msg = f"Unknown character '{mut.character_name}' in epistemic mutation."
                raise ValidationGateError(msg)
            if mut.fact_key not in state.facts:
                msg = f"Unknown fact_key '{mut.fact_key}' in epistemic mutation."
                raise ValidationGateError(msg)
            state.knowledge_history = [
                e
                for e in state.knowledge_history
                if not (
                    e.character_name == mut.character_name
                    and e.fact_key == mut.fact_key
                    and e.learned_in_episode_num == draft.episode_number
                )
            ]
            state.knowledge_history.append(
                CharacterKnowledgeEntry(
                    character_name=mut.character_name,
                    fact_key=mut.fact_key,
                    epistemic_state=mut.new_state,
                    learned_in_episode_num=draft.episode_number,
                    source_note=mut.source_note,
                )
            )

        for dead_name in draft.character_deaths:
            existing = state.characters.get(dead_name)
            if existing is None:
                msg = f"Unknown character '{dead_name}' in character_deaths."
                raise ValidationGateError(msg)
            state.characters[dead_name] = existing.model_copy(
                update={"is_alive": False, "died_episode_num": draft.episode_number}
            )

        existing_outline = state.outlines.get(draft.episode_number)
        if existing_outline is not None:
            state.outlines[draft.episode_number] = existing_outline.model_copy(
                update={
                    "title": draft.title,
                    "target_duration_sec": draft.target_duration_sec,
                    "visual_continuity_override": (
                        draft.visual_continuity_override
                        if draft.visual_continuity_override is not None
                        else existing_outline.visual_continuity_override
                    ),
                }
            )

        state.timeline_events = [
            ev for ev in state.timeline_events if ev.episode_number != draft.episode_number
        ]
        state.timeline_events.extend(draft.timeline_events)
        state.episode_packages[draft.episode_number] = production_package_sha256
        state.episode_drafts[draft.episode_number] = draft
        if production_package is not None:
            state.episode_committed_packages[draft.episode_number] = production_package


class PostgresStoryBibleRepository:
    """PostgreSQL 16 ACID Story Bible repository enforcing composite workspace/series FKs."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def create_series_from_arc(
        self,
        *,
        workspace_id: uuid.UUID,
        channel_id: uuid.UUID,
        arc: SeasonArcPlan,
    ) -> uuid.UUID:
        with session_scope(self._session_factory) as session:
            series = StorySeries(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                channel_id=channel_id,
                slug=arc.series_slug,
                title=arc.series_title,
                premise=arc.premise,
                tone_guide=arc.tone_guide,
                total_planned_episodes=len(arc.episodes),
                narrator_tts_provider=arc.narrator_tts_provider,
                narrator_tts_model=arc.narrator_tts_model,
                narrator_voice_profile_id=arc.narrator_voice_profile_id,
                voice_seed=arc.voice_seed,
                voice_instructions=arc.voice_instructions,
                visual_continuity_json=(
                    arc.visual_continuity.model_dump(mode="json")
                    if arc.visual_continuity is not None
                    else {}
                ),
                max_film_duration_sec=arc.max_film_duration_sec,
                status=SeriesStatus.ACTIVE.value,
            )
            session.add(series)
            session.flush()

            char_id_by_name: dict[str, uuid.UUID] = {}
            for c in arc.characters:
                char_row = StoryCharacter(
                    id=uuid.uuid4(),
                    workspace_id=workspace_id,
                    series_id=series.id,
                    name=c.name,
                    role=c.role.value,
                    voice_id=c.voice_id,
                    visual_signature=c.visual_signature,
                    traits_json=dict(c.traits),
                    is_alive=c.is_alive,
                    introduced_episode_num=c.introduced_episode_num,
                    died_episode_num=c.died_episode_num,
                )
                session.add(char_row)
                char_id_by_name[c.name] = char_row.id

            fact_id_by_key: dict[str, uuid.UUID] = {}
            for f in arc.initial_facts:
                fact_row = StoryFact(
                    id=uuid.uuid4(),
                    workspace_id=workspace_id,
                    series_id=series.id,
                    fact_key=f.fact_key,
                    summary=f.summary,
                    category=f.category.value,
                    is_secret=f.is_secret,
                    introduced_episode_num=f.introduced_episode_num,
                    revealed_to_audience_episode_num=f.revealed_to_audience_episode_num,
                )
                session.add(fact_row)
                fact_id_by_key[f.fact_key] = fact_row.id

            for ep in arc.episodes:
                session.add(
                    StoryEpisode(
                        id=uuid.uuid4(),
                        workspace_id=workspace_id,
                        series_id=series.id,
                        episode_number=ep.episode_number,
                        title=ep.title,
                        synopsis=ep.synopsis,
                        hook_premise=ep.hook_premise,
                        cliffhanger_hook=ep.cliffhanger_hook,
                        featured_characters_json=list(ep.featured_characters),
                        facts_to_reveal_json=list(ep.facts_to_reveal),
                        visual_continuity_override_json=(
                            ep.visual_continuity_override.model_dump(mode="json")
                            if ep.visual_continuity_override is not None
                            else None
                        ),
                        target_duration_sec=ep.target_duration_sec,
                        status=EpisodeStatus.OUTLINED.value,
                    )
                )

            session.flush()

            for entry in arc.initial_knowledge:
                session.add(
                    CharacterKnowledgeState(
                        id=uuid.uuid4(),
                        workspace_id=workspace_id,
                        series_id=series.id,
                        character_id=char_id_by_name[entry.character_name],
                        fact_id=fact_id_by_key[entry.fact_key],
                        epistemic_state=entry.epistemic_state.value,
                        learned_in_episode_num=entry.learned_in_episode_num,
                        source_note=entry.source_note,
                    )
                )
            session.flush()
            return series.id

    def update_series_production_settings(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        narrator_tts_provider: str | None = _UNSET,
        narrator_tts_model: str | None = _UNSET,
        narrator_voice_profile_id: str | None = _UNSET,
        voice_seed: int | None = _UNSET,
        voice_instructions: str = _UNSET,
        visual_continuity: VisualContinuitySpec | None = _UNSET,
        max_film_duration_sec: int = _UNSET,
    ) -> None:
        if max_film_duration_sec is not _UNSET and (
            max_film_duration_sec < 1 or max_film_duration_sec > MAX_FILM_DURATION_SEC
        ):
            msg = (
                f"max_film_duration_sec must be in 1..{MAX_FILM_DURATION_SEC}, "
                f"got {max_film_duration_sec}."
            )
            raise ValidationGateError(msg)
        if voice_seed is not _UNSET and voice_seed is not None and voice_seed < 0:
            msg = f"voice_seed must be >= 0, got {voice_seed}."
            raise ValidationGateError(msg)

        with session_scope(self._session_factory) as session:
            series = session.scalar(
                select(StorySeries)
                .where(
                    StorySeries.workspace_id == workspace_id,
                    StorySeries.id == series_id,
                )
                .with_for_update()
            )
            if series is None:
                msg = f"StorySeries not found: {series_id} in workspace {workspace_id}"
                raise LookupError(msg)

            if narrator_tts_provider is not _UNSET:
                series.narrator_tts_provider = narrator_tts_provider
            if narrator_tts_model is not _UNSET:
                series.narrator_tts_model = narrator_tts_model
            if narrator_voice_profile_id is not _UNSET:
                series.narrator_voice_profile_id = narrator_voice_profile_id
            if voice_seed is not _UNSET:
                series.voice_seed = voice_seed
            if voice_instructions is not _UNSET:
                series.voice_instructions = voice_instructions
            if visual_continuity is not _UNSET:
                series.visual_continuity_json = (
                    visual_continuity.model_dump(mode="json")
                    if visual_continuity is not None
                    else {}
                )
            if max_film_duration_sec is not _UNSET:
                series.max_film_duration_sec = max_film_duration_sec
            session.flush()

    def load_snapshot(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        up_to_episode: int,
    ) -> StoryBibleSnapshot:
        with session_scope(self._session_factory) as session:
            series = session.scalar(
                select(StorySeries).where(
                    StorySeries.workspace_id == workspace_id,
                    StorySeries.id == series_id,
                )
            )
            if series is None:
                msg = f"StorySeries not found: {series_id} in workspace {workspace_id}"
                raise LookupError(msg)

            char_rows = list(
                session.scalars(
                    select(StoryCharacter).where(
                        StoryCharacter.workspace_id == workspace_id,
                        StoryCharacter.series_id == series_id,
                    )
                )
            )
            char_name_by_id: dict[uuid.UUID, str] = {}
            characters: dict[str, CharacterProfile] = {}
            for c in char_rows:
                raw_char = CharacterProfile(
                    name=c.name,
                    role=CharacterRole(c.role),
                    voice_id=c.voice_id,
                    visual_signature=c.visual_signature,
                    traits={str(k): str(v) for k, v in c.traits_json.items()},
                    is_alive=c.is_alive,
                    introduced_episode_num=c.introduced_episode_num,
                    died_episode_num=c.died_episode_num,
                )
                projected = _derive_character_at_episode(raw_char, up_to_episode=up_to_episode)
                if projected is not None:
                    char_name_by_id[c.id] = c.name
                    characters[c.name] = projected

            ep_rows = list(
                session.scalars(
                    select(StoryEpisode)
                    .where(
                        StoryEpisode.workspace_id == workspace_id,
                        StoryEpisode.series_id == series_id,
                    )
                    .order_by(StoryEpisode.episode_number.asc())
                )
            )
            all_scripts: list[tuple[int, dict[str, Any] | EpisodeScriptDraft | None]] = [
                (ep.episode_number, ep.script_json) for ep in ep_rows
            ]
            future_fact_keys = _extract_future_episode_new_fact_keys(
                all_scripts, up_to_episode=up_to_episode
            )
            fact_cutoff = 1 if up_to_episode <= 0 else up_to_episode
            fact_rows = list(
                session.scalars(
                    select(StoryFact).where(
                        StoryFact.workspace_id == workspace_id,
                        StoryFact.series_id == series_id,
                        StoryFact.introduced_episode_num <= fact_cutoff,
                    )
                )
            )
            fact_key_by_id: dict[uuid.UUID, str] = {}
            facts: dict[str, StoryFactSpec] = {}
            for f in fact_rows:
                if f.fact_key in future_fact_keys:
                    continue
                fact_key_by_id[f.id] = f.fact_key
                facts[f.fact_key] = StoryFactSpec(
                    fact_key=f.fact_key,
                    summary=f.summary,
                    category=FactCategory(f.category),
                    is_secret=f.is_secret,
                    introduced_episode_num=f.introduced_episode_num,
                    revealed_to_audience_episode_num=f.revealed_to_audience_episode_num,
                )

            ks_rows = list(
                session.scalars(
                    select(CharacterKnowledgeState)
                    .where(
                        CharacterKnowledgeState.workspace_id == workspace_id,
                        CharacterKnowledgeState.series_id == series_id,
                        CharacterKnowledgeState.learned_in_episode_num <= max(0, up_to_episode),
                    )
                    .order_by(CharacterKnowledgeState.learned_in_episode_num.asc())
                )
            )
            knowledge_history = tuple(
                sorted(
                    (
                        CharacterKnowledgeEntry(
                            character_name=char_name_by_id[row.character_id],
                            fact_key=fact_key_by_id[row.fact_id],
                            epistemic_state=EpistemicState(row.epistemic_state),
                            learned_in_episode_num=row.learned_in_episode_num,
                            source_note=row.source_note,
                        )
                        for row in ks_rows
                        if row.character_id in char_name_by_id and row.fact_id in fact_key_by_id
                    ),
                    key=lambda e: (e.learned_in_episode_num, e.character_name, e.fact_key),
                )
            )

            default_cast = tuple(sorted(characters.keys())[:3]) or ("Protagonist",)
            outlines: dict[int, EpisodeOutline] = {}
            for ep in ep_rows:
                stored_cast = tuple(str(n) for n in ep.featured_characters_json if str(n))
                stored_reveals = tuple(str(f) for f in ep.facts_to_reveal_json if str(f))
                outlines[ep.episode_number] = EpisodeOutline(
                    episode_number=ep.episode_number,
                    title=ep.title,
                    synopsis=ep.synopsis,
                    hook_premise=ep.hook_premise,
                    cliffhanger_hook=ep.cliffhanger_hook or "Unresolved suspense cliffhanger.",
                    featured_characters=stored_cast or default_cast,
                    facts_to_reveal=stored_reveals,
                    target_duration_sec=ep.target_duration_sec,
                    visual_continuity_override=_parse_visual_continuity_dict(
                        ep.visual_continuity_override_json
                    ),
                )

            tl_rows = list(
                session.scalars(
                    select(StoryTimelineEvent)
                    .where(
                        StoryTimelineEvent.workspace_id == workspace_id,
                        StoryTimelineEvent.series_id == series_id,
                        StoryTimelineEvent.episode_number <= up_to_episode,
                    )
                    .order_by(
                        StoryTimelineEvent.episode_number.asc(),
                        StoryTimelineEvent.sequence_order.asc(),
                    )
                )
            )
            timeline_events = tuple(
                TimelineEventSpec(
                    episode_number=ev.episode_number,
                    sequence_order=ev.sequence_order,
                    in_world_timestamp=ev.in_world_timestamp,
                    location=ev.location,
                    description=ev.description,
                    involved_character_names=tuple(str(n) for n in ev.involved_character_names),
                )
                for ev in tl_rows
            )

            historical_scripts = [
                (ep_num, script_raw)
                for ep_num, script_raw in all_scripts
                if ep_num <= up_to_episode
            ]
            active_props, historical_clues = replay_historical_episode_scripts(historical_scripts)

            return StoryBibleSnapshot(
                workspace_id=series.workspace_id,
                channel_id=series.channel_id,
                series_id=series.id,
                series_slug=series.slug,
                series_title=series.title,
                premise=series.premise,
                tone_guide=series.tone_guide,
                total_planned_episodes=series.total_planned_episodes,
                as_of_episode=up_to_episode,
                characters=characters,
                facts=facts,
                knowledge_history=knowledge_history,
                outlines=outlines,
                timeline_events=timeline_events,
                active_props=active_props,
                historical_clues=historical_clues,
                narrator_tts_provider=series.narrator_tts_provider,
                narrator_tts_model=series.narrator_tts_model,
                narrator_voice_profile_id=series.narrator_voice_profile_id,
                voice_seed=series.voice_seed,
                voice_instructions=series.voice_instructions or "",
                visual_continuity=_parse_visual_continuity_dict(series.visual_continuity_json),
                max_film_duration_sec=series.max_film_duration_sec,
            )

    def commit_episode_mutations(
        self,
        *,
        workspace_id: uuid.UUID,
        series_id: uuid.UUID,
        draft: EpisodeScriptDraft,
        production_package_sha256: str,
        production_package: ProductionPackage | None = None,
    ) -> None:
        script_payload = _serialize_committed_script_json(
            draft=draft,
            production_package=production_package,
            production_package_sha256=production_package_sha256,
        )
        with session_scope(self._session_factory) as session:
            series = session.scalar(
                select(StorySeries)
                .where(StorySeries.workspace_id == workspace_id, StorySeries.id == series_id)
                .with_for_update()
            )
            if series is None:
                msg = f"StorySeries not found: {series_id}"
                raise LookupError(msg)

            chars = {
                c.name: c
                for c in session.scalars(
                    select(StoryCharacter).where(
                        StoryCharacter.workspace_id == workspace_id,
                        StoryCharacter.series_id == series_id,
                    )
                )
            }
            facts = {
                f.fact_key: f
                for f in session.scalars(
                    select(StoryFact).where(
                        StoryFact.workspace_id == workspace_id,
                        StoryFact.series_id == series_id,
                    )
                )
            }

            for new_fact in draft.new_facts:
                if new_fact.fact_key in facts:
                    msg = f"Duplicate fact_key '{new_fact.fact_key}' already exists."
                    raise ValidationGateError(msg)
                row = StoryFact(
                    id=uuid.uuid4(),
                    workspace_id=workspace_id,
                    series_id=series_id,
                    fact_key=new_fact.fact_key,
                    summary=new_fact.summary,
                    category=new_fact.category.value,
                    is_secret=new_fact.is_secret,
                    introduced_episode_num=draft.episode_number,
                    revealed_to_audience_episode_num=new_fact.revealed_to_audience_episode_num,
                )
                session.add(row)
                facts[new_fact.fact_key] = row
            session.flush()

            for mut in draft.epistemic_mutations:
                char_row = chars.get(mut.character_name)
                fact_row = facts.get(mut.fact_key)
                if char_row is None or fact_row is None:
                    msg = (
                        f"Epistemic mutation references missing entity "
                        f"({mut.character_name}, {mut.fact_key})."
                    )
                    raise ValidationGateError(msg)
                existing_ks = session.scalar(
                    select(CharacterKnowledgeState).where(
                        CharacterKnowledgeState.workspace_id == workspace_id,
                        CharacterKnowledgeState.series_id == series_id,
                        CharacterKnowledgeState.character_id == char_row.id,
                        CharacterKnowledgeState.fact_id == fact_row.id,
                        CharacterKnowledgeState.learned_in_episode_num == draft.episode_number,
                    )
                )
                if existing_ks is not None:
                    existing_ks.epistemic_state = mut.new_state.value
                    existing_ks.source_note = mut.source_note
                else:
                    session.add(
                        CharacterKnowledgeState(
                            id=uuid.uuid4(),
                            workspace_id=workspace_id,
                            series_id=series_id,
                            character_id=char_row.id,
                            fact_id=fact_row.id,
                            epistemic_state=mut.new_state.value,
                            learned_in_episode_num=draft.episode_number,
                            source_note=mut.source_note,
                        )
                    )

            for dead_name in draft.character_deaths:
                char_row = chars.get(dead_name)
                if char_row is None:
                    msg = f"Unknown character '{dead_name}' in character_deaths."
                    raise ValidationGateError(msg)
                char_row.is_alive = False
                char_row.died_episode_num = draft.episode_number

            session.execute(
                delete(StoryTimelineEvent).where(
                    StoryTimelineEvent.workspace_id == workspace_id,
                    StoryTimelineEvent.series_id == series_id,
                    StoryTimelineEvent.episode_number == draft.episode_number,
                )
            )
            for ev in draft.timeline_events:
                session.add(
                    StoryTimelineEvent(
                        id=uuid.uuid4(),
                        workspace_id=workspace_id,
                        series_id=series_id,
                        episode_number=draft.episode_number,
                        sequence_order=ev.sequence_order,
                        in_world_timestamp=ev.in_world_timestamp,
                        location=ev.location,
                        description=ev.description,
                        involved_character_names=list(ev.involved_characters),
                    )
                )

            episode_row = session.scalar(
                select(StoryEpisode)
                .where(
                    StoryEpisode.workspace_id == workspace_id,
                    StoryEpisode.series_id == series_id,
                    StoryEpisode.episode_number == draft.episode_number,
                )
                .with_for_update()
            )
            override_json = (
                draft.visual_continuity_override.model_dump(mode="json")
                if draft.visual_continuity_override is not None
                else None
            )
            if episode_row is None:
                episode_row = StoryEpisode(
                    id=uuid.uuid4(),
                    workspace_id=workspace_id,
                    series_id=series_id,
                    episode_number=draft.episode_number,
                    title=draft.title,
                    synopsis=draft.hook_line,
                    hook_premise=draft.hook_line,
                    cliffhanger_hook=draft.beats[-1].narration_text,
                    featured_characters_json=sorted(
                        {c for b in draft.beats for c in b.characters_present}
                    ),
                    facts_to_reveal_json=sorted({m.fact_key for m in draft.epistemic_mutations}),
                    visual_continuity_override_json=override_json,
                    target_duration_sec=draft.target_duration_sec,
                    status=EpisodeStatus.VALIDATED.value,
                    script_json=script_payload,
                    production_package_sha256=production_package_sha256,
                )
                session.add(episode_row)
            else:
                episode_row.title = draft.title
                episode_row.target_duration_sec = draft.target_duration_sec
                if override_json is not None:
                    episode_row.visual_continuity_override_json = override_json
                episode_row.status = EpisodeStatus.VALIDATED.value
                episode_row.script_json = script_payload
                episode_row.production_package_sha256 = production_package_sha256
            session.flush()
