"""Phase 3+ Fiction Engine: relational Story Bible, causal & visual continuity, and packaging."""

from media_platform.engines.fiction.continuity import (
    DEFAULT_CLICHE_PATTERNS,
    DeterministicContinuityValidator,
    NarrativeContinuityCritic,
    ValidatorConfig,
)
from media_platform.engines.fiction.engine import (
    MAX_SCRIPT_REVISIONS,
    FictionEngine,
    compile_production_package,
)
from media_platform.engines.fiction.schemas import (
    CharacterKnowledgeEntry,
    CharacterProfile,
    ContinuityReport,
    ContinuityViolation,
    EpistemicMutation,
    EpisodeOutline,
    EpisodeScriptDraft,
    FictionEpisodeResult,
    NarrativeCriticVerdict,
    NarrativeFunction,
    PropRecord,
    PropStateChange,
    ScriptBeat,
    SeasonArcPlan,
    StoryBibleSnapshot,
    StoryFactSpec,
    TimelineEventSpec,
)
from media_platform.engines.fiction.story_bible import (
    InMemoryStoryBibleRepository,
    PostgresStoryBibleRepository,
    StoryBibleRepositoryPort,
)

__all__ = [
    "DEFAULT_CLICHE_PATTERNS",
    "MAX_SCRIPT_REVISIONS",
    "CharacterKnowledgeEntry",
    "CharacterProfile",
    "ContinuityReport",
    "ContinuityViolation",
    "DeterministicContinuityValidator",
    "EpistemicMutation",
    "EpisodeOutline",
    "EpisodeScriptDraft",
    "FictionEngine",
    "FictionEpisodeResult",
    "InMemoryStoryBibleRepository",
    "NarrativeContinuityCritic",
    "NarrativeCriticVerdict",
    "NarrativeFunction",
    "PostgresStoryBibleRepository",
    "PropRecord",
    "PropStateChange",
    "ScriptBeat",
    "SeasonArcPlan",
    "StoryBibleRepositoryPort",
    "StoryBibleSnapshot",
    "StoryFactSpec",
    "TimelineEventSpec",
    "ValidatorConfig",
    "compile_production_package",
]
