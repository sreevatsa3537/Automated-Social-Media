"""Phase 3+ Fiction Engine relational Story Bible & epistemic state SQLAlchemy 2.0 models."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from media_platform.core.constants import MAX_FILM_DURATION_SEC
from media_platform.db.models.core import Base


class SeriesStatus(StrEnum):
    PLANNING = "PLANNING"
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    ARCHIVED = "ARCHIVED"


class EpisodeStatus(StrEnum):
    OUTLINED = "OUTLINED"
    SCRIPTED = "SCRIPTED"
    VALIDATED = "VALIDATED"
    PRODUCED = "PRODUCED"
    PUBLISHED = "PUBLISHED"


class CharacterRole(StrEnum):
    PROTAGONIST = "PROTAGONIST"
    ANTAGONIST = "ANTAGONIST"
    SUPPORTING = "SUPPORTING"
    MYSTERY_FIGURE = "MYSTERY_FIGURE"


class FactCategory(StrEnum):
    # Narrative fact category enum member, not a hardcoded credential.
    SECRET = "SECRET"  # noqa: S105
    CLUE = "CLUE"
    EVENT = "EVENT"
    RULE = "RULE"
    LOCATION = "LOCATION"


class EpistemicState(StrEnum):
    UNAWARE = "UNAWARE"
    SUSPECTS = "SUSPECTS"
    KNOWS = "KNOWS"
    BELIEVES_FALSEHOOD = "BELIEVES_FALSEHOOD"


class StorySeries(Base):
    """Serialized fiction series with persistent narrator lock, visual bible & <=300s cap."""

    __tablename__ = "story_series"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    premise: Mapped[str] = mapped_column(Text, nullable=False)
    genre: Mapped[str] = mapped_column(
        String(48),
        nullable=False,
        default="psychological_thriller",
        server_default=text("'psychological_thriller'"),
    )
    tone_guide: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    total_planned_episodes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=10, server_default=text("10")
    )
    narrator_tts_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    narrator_tts_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    narrator_voice_profile_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    voice_seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    voice_instructions: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    visual_continuity_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    max_film_duration_sec: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=MAX_FILM_DURATION_SEC,
        server_default=text("300"),
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=SeriesStatus.PLANNING.value,
        server_default=text("'PLANNING'"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_story_series_ws_id"),
        UniqueConstraint("workspace_id", "channel_id", "slug", name="uq_story_series_ws_ch_slug"),
        ForeignKeyConstraint(
            ["workspace_id", "channel_id"],
            ["channels.workspace_id", "channels.id"],
            ondelete="CASCADE",
            name="fk_story_series_channel_ws",
        ),
        CheckConstraint("total_planned_episodes >= 1", name="ck_story_series_planned_eps_pos"),
        CheckConstraint(
            "status IN ('PLANNING', 'ACTIVE', 'COMPLETED', 'ARCHIVED')",
            name="ck_story_series_status",
        ),
        CheckConstraint(
            "max_film_duration_sec >= 1 AND max_film_duration_sec <= 300",
            name="ck_story_series_max_film_dur_bounds",
        ),
        CheckConstraint(
            "voice_seed IS NULL OR voice_seed >= 0",
            name="ck_story_series_voice_seed_nonneg",
        ),
        Index("ix_story_series_workspace_id", "workspace_id"),
        Index("ix_story_series_channel_id", "channel_id"),
    )


class StoryCharacter(Base):
    """Canonical character sheet with consistent voice_id, visual_signature, and life status."""

    __tablename__ = "story_characters"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    series_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    role: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=CharacterRole.SUPPORTING.value,
        server_default=text("'SUPPORTING'"),
    )
    voice_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="kokoro_af_heart",
        server_default=text("'kokoro_af_heart'"),
    )
    visual_signature: Mapped[str] = mapped_column(Text, nullable=False)
    traits_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    is_alive: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    introduced_episode_num: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    died_episode_num: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "series_id", "id", name="uq_story_characters_ws_series_id"),
        UniqueConstraint(
            "workspace_id", "series_id", "name", name="uq_story_characters_ws_series_name"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "series_id"],
            ["story_series.workspace_id", "story_series.id"],
            ondelete="CASCADE",
            name="fk_story_characters_series_ws",
        ),
        CheckConstraint(
            "role IN ('PROTAGONIST', 'ANTAGONIST', 'SUPPORTING', 'MYSTERY_FIGURE')",
            name="ck_story_characters_role",
        ),
        CheckConstraint("introduced_episode_num >= 1", name="ck_story_characters_intro_ep_pos"),
        CheckConstraint(
            "died_episode_num IS NULL OR died_episode_num >= introduced_episode_num",
            name="ck_story_characters_death_ge_intro",
        ),
        Index("ix_story_characters_series_id", "series_id"),
    )


class StoryEpisode(Base):
    """Single episode storing outline, cast/reveals, visual overrides, target duration & script."""

    __tablename__ = "story_episodes"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    series_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    episode_number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    synopsis: Mapped[str] = mapped_column(Text, nullable=False)
    hook_premise: Mapped[str] = mapped_column(Text, nullable=False)
    cliffhanger_hook: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    featured_characters_json: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    facts_to_reveal_json: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    visual_continuity_override_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )
    target_duration_sec: Mapped[int] = mapped_column(
        Integer, nullable=False, default=60, server_default=text("60")
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=EpisodeStatus.OUTLINED.value,
        server_default=text("'OUTLINED'"),
    )
    script_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    production_package_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "series_id", "id", name="uq_story_episodes_ws_series_id"),
        UniqueConstraint(
            "workspace_id", "series_id", "episode_number", name="uq_story_episodes_ws_series_num"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "series_id"],
            ["story_series.workspace_id", "story_series.id"],
            ondelete="CASCADE",
            name="fk_story_episodes_series_ws",
        ),
        CheckConstraint("episode_number >= 1", name="ck_story_episodes_num_pos"),
        CheckConstraint(
            "status IN ('OUTLINED', 'SCRIPTED', 'VALIDATED', 'PRODUCED', 'PUBLISHED')",
            name="ck_story_episodes_status",
        ),
        CheckConstraint(
            "target_duration_sec >= 1 AND target_duration_sec <= 300",
            name="ck_story_episodes_target_dur_bounds",
        ),
        Index("ix_story_episodes_series_id", "series_id"),
    )


class StoryFact(Base):
    """Canonical world fact, clue, or hidden secret tracked across a serialized arc."""

    __tablename__ = "story_facts"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    series_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    fact_key: Mapped[str] = mapped_column(String(96), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=FactCategory.SECRET.value,
        server_default=text("'SECRET'"),
    )
    is_secret: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    introduced_episode_num: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    revealed_to_audience_episode_num: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "series_id", "id", name="uq_story_facts_ws_series_id"),
        UniqueConstraint(
            "workspace_id", "series_id", "fact_key", name="uq_story_facts_ws_series_key"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "series_id"],
            ["story_series.workspace_id", "story_series.id"],
            ondelete="CASCADE",
            name="fk_story_facts_series_ws",
        ),
        CheckConstraint(
            "category IN ('SECRET', 'CLUE', 'EVENT', 'RULE', 'LOCATION')",
            name="ck_story_facts_category",
        ),
        CheckConstraint("introduced_episode_num >= 1", name="ck_story_facts_intro_ep_pos"),
        CheckConstraint(
            "revealed_to_audience_episode_num IS NULL "
            "OR revealed_to_audience_episode_num >= introduced_episode_num",
            name="ck_story_facts_reveal_ge_intro",
        ),
        Index("ix_story_facts_series_id", "series_id"),
    )


class CharacterKnowledgeState(Base):
    """Epistemic matrix recording what each character knows/suspects as of a given episode.

    `learned_in_episode_num == 0` represents pre-series baseline knowledge entering Episode 1.
    """

    __tablename__ = "character_knowledge_states"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    series_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    character_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    fact_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    epistemic_state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=EpistemicState.UNAWARE.value,
        server_default=text("'UNAWARE'"),
    )
    learned_in_episode_num: Mapped[int] = mapped_column(Integer, nullable=False)
    source_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "series_id",
            "character_id",
            "fact_id",
            "learned_in_episode_num",
            name="uq_char_knowledge_ws_series_char_fact_ep",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "series_id", "character_id"],
            [
                "story_characters.workspace_id",
                "story_characters.series_id",
                "story_characters.id",
            ],
            ondelete="CASCADE",
            name="fk_char_knowledge_char_ws_series",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "series_id", "fact_id"],
            ["story_facts.workspace_id", "story_facts.series_id", "story_facts.id"],
            ondelete="CASCADE",
            name="fk_char_knowledge_fact_ws_series",
        ),
        CheckConstraint(
            "epistemic_state IN ('UNAWARE', 'SUSPECTS', 'KNOWS', 'BELIEVES_FALSEHOOD')",
            name="ck_char_knowledge_state",
        ),
        CheckConstraint("learned_in_episode_num >= 0", name="ck_char_knowledge_ep_nonneg"),
        Index("ix_char_knowledge_series_char", "series_id", "character_id"),
        Index("ix_char_knowledge_series_fact", "series_id", "fact_id"),
    )


class StoryTimelineEvent(Base):
    """Chronological in-world event log enforcing continuity across serialized episodes."""

    __tablename__ = "story_timeline_events"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    series_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    episode_number: Mapped[int] = mapped_column(Integer, nullable=False)
    sequence_order: Mapped[int] = mapped_column(Integer, nullable=False)
    in_world_timestamp: Mapped[str] = mapped_column(String(64), nullable=False)
    location: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    involved_character_names: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "series_id",
            "episode_number",
            "sequence_order",
            name="uq_story_timeline_ws_series_ep_seq",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "series_id"],
            ["story_series.workspace_id", "story_series.id"],
            ondelete="CASCADE",
            name="fk_story_timeline_series_ws",
        ),
        CheckConstraint("episode_number >= 1", name="ck_story_timeline_ep_pos"),
        CheckConstraint("sequence_order >= 0", name="ck_story_timeline_seq_nonneg"),
        Index("ix_story_timeline_series_ep", "series_id", "episode_number"),
    )
