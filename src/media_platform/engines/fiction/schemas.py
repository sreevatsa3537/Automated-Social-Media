"""Strict Pydantic v2 domain schemas for Fiction Engine Story Bible, causal beats & continuity."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from media_platform.contracts.production_package import (
    EnvironmentType,
    ProductionPackage,
    TimeOfDay,
    VisualContinuitySpec,
)
from media_platform.core.constants import MAX_FILM_DURATION_SEC
from media_platform.db.models.fiction import CharacterRole, EpistemicState, FactCategory

NarrativeFunction = Literal[
    "hook_anomaly",
    "protagonist_goal",
    "personal_stakes",
    "discovery",
    "escalation",
    "decision",
    "consequence",
    "reversal",
    "payoff",
    "setup",
    "transition",
]


class PropRecord(BaseModel):
    """Canonical recurring prop entry tracked in the episode prop continuity ledger."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prop_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$")
    description: str = Field(min_length=3, max_length=300)
    location_id: str = Field(min_length=1, max_length=96)
    state: str = Field(min_length=1, max_length=120)
    holder: str | None = Field(default=None, max_length=120)
    introduced_scene_index: int = Field(default=0, ge=0)
    last_changed_scene_index: int = Field(default=0, ge=0)
    last_change_reason: str = Field(default="", max_length=300)


class PropStateChange(BaseModel):
    """Explicit causal state transition for a tracked recurring prop inside a beat."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prop_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$")
    new_state: str = Field(min_length=1, max_length=120)
    new_location_id: str | None = Field(default=None, max_length=96)
    new_holder: str | None = Field(default=None, max_length=120)
    reason: str = Field(default="", max_length=300)


class HistoricalPropState(BaseModel):
    """Immutable cross-episode recurring prop state reconstructed from committed scripts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prop_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$")
    description: str = Field(min_length=3, max_length=300)
    location_id: str = Field(min_length=1, max_length=96)
    state: str = Field(min_length=1, max_length=120)
    holder: str | None = Field(default=None, max_length=120)
    introduced_episode_num: int = Field(ge=1)
    introduced_scene_index: int = Field(default=0, ge=0)
    last_changed_episode_num: int = Field(ge=1)
    last_changed_scene_index: int = Field(default=0, ge=0)
    last_change_reason: str = Field(default="", max_length=300)
    is_removed_or_destroyed: bool = False


class HistoricalClueRecord(BaseModel):
    """Immutable cross-episode clue setup & payoff ledger entry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    clue_key: str = Field(min_length=1, max_length=96)
    setup_episode_num: int = Field(ge=1)
    setup_scene_index: int = Field(ge=0)
    source: str = Field(default="", max_length=300)
    paid_off: bool = False
    paid_off_episode_num: int | None = Field(default=None, ge=1)
    paid_off_scene_index: int | None = Field(default=None, ge=0)


class CharacterProfile(BaseModel):
    """Canonical character definition tracked in the relational Story Bible."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    role: CharacterRole = CharacterRole.SUPPORTING
    voice_id: str = Field(default="kokoro_af_heart", min_length=1, max_length=64)
    visual_signature: str = Field(min_length=5, max_length=500)
    traits: dict[str, str] = Field(default_factory=dict)
    is_alive: bool = True
    introduced_episode_num: int = Field(default=1, ge=1)
    died_episode_num: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _validate_life_state(self) -> CharacterProfile:
        if self.died_episode_num is not None and self.died_episode_num < self.introduced_episode_num:
            msg = "died_episode_num cannot be earlier than introduced_episode_num."
            raise ValueError(msg)
        return self


class StoryFactSpec(BaseModel):
    """Canonical world fact, clue, or hidden secret in the Story Bible."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fact_key: str = Field(min_length=2, max_length=96, pattern=r"^[a-z0-9_]+$")
    summary: str = Field(min_length=5, max_length=500)
    category: FactCategory = FactCategory.SECRET
    is_secret: bool = True
    introduced_episode_num: int = Field(default=1, ge=1)
    revealed_to_audience_episode_num: int | None = Field(default=None, ge=1)


class CharacterKnowledgeEntry(BaseModel):
    """Point-in-time epistemic state for a character regarding a specific StoryFact.

    `learned_in_episode_num == 0` represents pre-series baseline knowledge entering Episode 1.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    character_name: str = Field(min_length=1, max_length=120)
    fact_key: str = Field(min_length=2, max_length=96, pattern=r"^[a-z0-9_]+$")
    epistemic_state: EpistemicState
    learned_in_episode_num: int = Field(default=0, ge=0)
    source_note: str | None = Field(default=None, max_length=300)


class TimelineEventSpec(BaseModel):
    """Chronological in-world event for continuity tracking."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    episode_number: int = Field(ge=1)
    sequence_order: int = Field(ge=0)
    in_world_timestamp: str = Field(min_length=1, max_length=64)
    location: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=5, max_length=500)
    involved_characters: tuple[str, ...] = Field(default_factory=tuple)


class EpisodeOutline(BaseModel):
    """High-level beat plan for one episode inside a multi-episode season arc."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    episode_number: int = Field(ge=1)
    title: str = Field(min_length=3, max_length=160)
    synopsis: str = Field(min_length=15, max_length=800)
    hook_premise: str = Field(min_length=8, max_length=300)
    cliffhanger_hook: str = Field(min_length=5, max_length=300)
    featured_characters: tuple[str, ...] = Field(min_length=1, max_length=10)
    facts_to_reveal: tuple[str, ...] = Field(default_factory=tuple)
    target_duration_sec: int = Field(default=60, ge=1, le=MAX_FILM_DURATION_SEC)
    visual_continuity_override: VisualContinuitySpec | None = None


class SeasonArcPlan(BaseModel):
    """Structured N-episode serialized thriller blueprint validated before DB persistence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    series_slug: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9_-]+$")
    series_title: str = Field(min_length=3, max_length=160)
    premise: str = Field(min_length=20, max_length=1200)
    tone_guide: str = Field(min_length=10, max_length=800)
    characters: tuple[CharacterProfile, ...] = Field(min_length=1, max_length=20)
    initial_facts: tuple[StoryFactSpec, ...] = Field(min_length=1, max_length=40)
    initial_knowledge: tuple[CharacterKnowledgeEntry, ...] = Field(default_factory=tuple)
    episodes: tuple[EpisodeOutline, ...] = Field(min_length=1, max_length=30)
    narrator_tts_provider: str | None = Field(default=None, max_length=64)
    narrator_tts_model: str | None = Field(default=None, max_length=128)
    narrator_voice_profile_id: str | None = Field(default=None, max_length=128)
    voice_seed: int | None = Field(default=None, ge=0)
    voice_instructions: str = Field(default="", max_length=500)
    visual_continuity: VisualContinuitySpec | None = None
    max_film_duration_sec: int = Field(
        default=MAX_FILM_DURATION_SEC, ge=1, le=MAX_FILM_DURATION_SEC
    )

    @model_validator(mode="after")
    def _validate_arc_consistency(self) -> SeasonArcPlan:
        char_names = [c.name for c in self.characters]
        if len(set(char_names)) != len(char_names):
            msg = "SeasonArcPlan characters must have unique names."
            raise ValueError(msg)
        char_set = set(char_names)

        fact_keys = [f.fact_key for f in self.initial_facts]
        if len(set(fact_keys)) != len(fact_keys):
            msg = "SeasonArcPlan initial_facts must have unique fact_key values."
            raise ValueError(msg)
        fact_set = set(fact_keys)

        for entry in self.initial_knowledge:
            if entry.character_name not in char_set:
                msg = f"initial_knowledge references unknown character '{entry.character_name}'."
                raise ValueError(msg)
            if entry.fact_key not in fact_set:
                msg = f"initial_knowledge references unknown fact_key '{entry.fact_key}'."
                raise ValueError(msg)

        ep_nums = [ep.episode_number for ep in self.episodes]
        expected_nums = list(range(1, len(self.episodes) + 1))
        if ep_nums != expected_nums:
            msg = f"Episodes must be numbered contiguously 1..{len(self.episodes)}, got {ep_nums}."
            raise ValueError(msg)

        for ep in self.episodes:
            if ep.target_duration_sec > self.max_film_duration_sec:
                msg = (
                    f"Episode {ep.episode_number} target_duration_sec ({ep.target_duration_sec}s) "
                    f"exceeds series max_film_duration_sec ({self.max_film_duration_sec}s)."
                )
                raise ValueError(msg)
            for cname in ep.featured_characters:
                if cname not in char_set:
                    msg = f"Episode {ep.episode_number} references unknown character '{cname}'."
                    raise ValueError(msg)
        return self


class ScriptBeat(BaseModel):
    """Single visual/narration beat inside an EpisodeScriptDraft with causal & setting metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    speaker: str = Field(default="NARRATOR", min_length=1, max_length=120)
    narration_text: str = Field(min_length=4, max_length=600)
    visual_prompt: str = Field(min_length=10, max_length=900)
    camera_motion: Literal["static", "zoom_in", "zoom_out", "pan_left", "pan_right"] = "zoom_in"
    transition_in: Literal["cut", "fade", "dissolve"] = "fade"
    target_duration_sec: float = Field(default=6.0, gt=1.0, le=30.0)
    characters_present: tuple[str, ...] = Field(default_factory=tuple)
    facts_referenced_by_characters: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    is_flashback: bool = False

    # Structured causal narrative & visual continuity metadata (Stage 2 & Stage 3)
    narrative_function: NarrativeFunction | None = None
    protagonist_objective: str = Field(default="", max_length=300)
    action: str = Field(default="", max_length=300)
    information_revealed: str = Field(default="", max_length=300)
    obstacle_or_conflict: str = Field(default="", max_length=300)
    cause_from_previous_beat: str = Field(default="", max_length=300)
    consequence: str = Field(default="", max_length=300)
    location_id: str = Field(default="", max_length=96)
    location_description: str = Field(default="", max_length=400)
    environment_type: EnvironmentType | None = None
    time_of_day: TimeOfDay | None = None
    lighting_override: str = Field(default="", max_length=300)
    transition_reason: str = Field(default="", max_length=300)
    prop_changes: tuple[PropStateChange, ...] = Field(default_factory=tuple, max_length=10)
    clue_setup_keys: tuple[str, ...] = Field(default_factory=tuple, max_length=10)
    clue_payoff_keys: tuple[str, ...] = Field(default_factory=tuple, max_length=10)


class EpistemicMutation(BaseModel):
    """Knowledge-state transition occurring at a specific beat within an episode."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    character_name: str = Field(min_length=1, max_length=120)
    fact_key: str = Field(min_length=2, max_length=96, pattern=r"^[a-z0-9_]+$")
    new_state: EpistemicState
    revealed_in_scene_index: int = Field(ge=0)
    source_note: str = Field(min_length=3, max_length=300)


class EpisodeScriptDraft(BaseModel):
    """LLM-generated episode script draft subject to two-stage continuity validation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    episode_number: int = Field(ge=1)
    title: str = Field(min_length=3, max_length=160)
    hook_line: str = Field(min_length=10, max_length=240)
    protagonist_goal: str = Field(default="", max_length=300)
    personal_stakes: str = Field(default="", max_length=300)
    target_duration_sec: int = Field(default=60, ge=1, le=MAX_FILM_DURATION_SEC)
    beats: tuple[ScriptBeat, ...] = Field(min_length=3, max_length=20)
    initial_props: tuple[PropRecord, ...] = Field(default_factory=tuple, max_length=20)
    new_facts: tuple[StoryFactSpec, ...] = Field(default_factory=tuple)
    epistemic_mutations: tuple[EpistemicMutation, ...] = Field(default_factory=tuple)
    character_deaths: tuple[str, ...] = Field(default_factory=tuple)
    timeline_events: tuple[TimelineEventSpec, ...] = Field(default_factory=tuple)
    voice_id: str = Field(default="kokoro_af_heart", min_length=1, max_length=128)
    bgm_mood: str = Field(default="dark_tension", min_length=1, max_length=64)
    visual_continuity_override: VisualContinuitySpec | None = None
    publish_title: str = Field(min_length=3, max_length=100)
    publish_description: str = Field(default="", max_length=2000)
    publish_tags: tuple[str, ...] = Field(default_factory=tuple, max_length=20)


class StoryBibleSnapshot(BaseModel):
    """Immutable point-in-time Story Bible state loaded before scripting episode N."""

    model_config = ConfigDict(frozen=True)

    workspace_id: uuid.UUID
    channel_id: uuid.UUID
    series_id: uuid.UUID
    series_slug: str
    series_title: str
    premise: str
    tone_guide: str
    total_planned_episodes: int
    as_of_episode: int
    characters: dict[str, CharacterProfile]
    facts: dict[str, StoryFactSpec]
    knowledge_history: tuple[CharacterKnowledgeEntry, ...]
    outlines: dict[int, EpisodeOutline]
    timeline_events: tuple[TimelineEventSpec, ...]
    active_props: dict[str, HistoricalPropState] = Field(default_factory=dict)
    historical_clues: dict[str, HistoricalClueRecord] = Field(default_factory=dict)
    narrator_tts_provider: str | None = None
    narrator_tts_model: str | None = None
    narrator_voice_profile_id: str | None = None
    voice_seed: int | None = None
    voice_instructions: str = ""
    visual_continuity: VisualContinuitySpec | None = None
    max_film_duration_sec: int = Field(
        default=MAX_FILM_DURATION_SEC, ge=1, le=MAX_FILM_DURATION_SEC
    )

    def get_character_knowledge(
        self,
        character_name: str,
        fact_key: str,
        *,
        as_of_episode: int | None = None,
    ) -> EpistemicState:
        """Return latest recorded EpistemicState for (character, fact) up to `as_of_episode`."""
        cutoff = self.as_of_episode if as_of_episode is None else as_of_episode
        latest_ep = -1
        state = EpistemicState.UNAWARE
        for entry in self.knowledge_history:
            if (
                entry.character_name == character_name
                and entry.fact_key == fact_key
                and entry.learned_in_episode_num <= cutoff
                and entry.learned_in_episode_num >= latest_ep
            ):
                latest_ep = entry.learned_in_episode_num
                state = entry.epistemic_state
        return state

    def is_character_alive_entering_episode(self, character_name: str, episode_number: int) -> bool:
        """Return True iff character is introduced by `episode_number` and did not die prior."""
        char = self.characters.get(character_name)
        if char is None or char.introduced_episode_num > episode_number:
            return False
        if char.died_episode_num is not None:
            return char.died_episode_num >= episode_number
        return char.is_alive


class ContinuityViolation(BaseModel):
    """Actionable deterministic or critic continuity defect with targeted repair hint."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=2, max_length=64)
    severity: Literal["ERROR", "WARNING"]
    scene_index: int | None = None
    message: str = Field(min_length=5, max_length=500)
    repair_hint: str = Field(min_length=5, max_length=500)


class ContinuityReport(BaseModel):
    """Structured outcome of Stage 1 deterministic + optional Stage 2 LLM continuity gates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    violations: tuple[ContinuityViolation, ...] = Field(default_factory=tuple)
    word_count: int = Field(ge=0)
    hook_word_count: int = Field(ge=0)
    estimated_duration_sec: float = Field(ge=0.0)
    cliche_hits: tuple[str, ...] = Field(default_factory=tuple)
    epistemic_checks_run: int = Field(default=0, ge=0)
    llm_critic_used: bool = False


class NarrativeCriticVerdict(BaseModel):
    """Strict schema returned by optional Stage 2 LLM narrative critic."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    issues: tuple[ContinuityViolation, ...] = Field(default_factory=tuple)


class FictionEpisodeResult(BaseModel):
    """Complete output of FictionEngine.generate_episode_package."""

    model_config = ConfigDict(frozen=True)

    series_id: uuid.UUID
    episode_number: int
    production_package: ProductionPackage
    production_package_sha256: str = Field(min_length=64, max_length=64)
    draft: EpisodeScriptDraft
    continuity_report: ContinuityReport
    revisions_used: int = Field(ge=0)
    total_cost_usd: Decimal = Field(ge=Decimal("0"))
