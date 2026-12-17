"""Phase 3 Fiction Engine relational Story Bible, epistemic states, and timeline tables.

Revision ID: 002_fiction_story_bible
Revises: 001_initial_core
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "002_fiction_story_bible"
down_revision: str | Sequence[str] | None = "001_initial_core"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "story_series",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("premise", sa.Text(), nullable=False),
        sa.Column(
            "genre",
            sa.String(length=48),
            nullable=False,
            server_default=sa.text("'psychological_thriller'"),
        ),
        sa.Column("tone_guide", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "total_planned_episodes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("10"),
        ),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'PLANNING'"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_story_series_ws_id"),
        sa.UniqueConstraint("workspace_id", "channel_id", "slug", name="uq_story_series_ws_ch_slug"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "channel_id"],
            ["channels.workspace_id", "channels.id"],
            ondelete="CASCADE",
            name="fk_story_series_channel_ws",
        ),
        sa.CheckConstraint("total_planned_episodes >= 1", name="ck_story_series_planned_eps_pos"),
        sa.CheckConstraint(
            "status IN ('PLANNING', 'ACTIVE', 'COMPLETED', 'ARCHIVED')",
            name="ck_story_series_status",
        ),
    )
    op.create_index("ix_story_series_workspace_id", "story_series", ["workspace_id"])
    op.create_index("ix_story_series_channel_id", "story_series", ["channel_id"])

    op.create_table(
        "story_characters",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("series_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column(
            "role",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'SUPPORTING'"),
        ),
        sa.Column(
            "voice_id",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'kokoro_af_heart'"),
        ),
        sa.Column("visual_signature", sa.Text(), nullable=False),
        sa.Column(
            "traits_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("is_alive", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "introduced_episode_num",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("died_episode_num", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "workspace_id", "series_id", "id", name="uq_story_characters_ws_series_id"
        ),
        sa.UniqueConstraint(
            "workspace_id", "series_id", "name", name="uq_story_characters_ws_series_name"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "series_id"],
            ["story_series.workspace_id", "story_series.id"],
            ondelete="CASCADE",
            name="fk_story_characters_series_ws",
        ),
        sa.CheckConstraint(
            "role IN ('PROTAGONIST', 'ANTAGONIST', 'SUPPORTING', 'MYSTERY_FIGURE')",
            name="ck_story_characters_role",
        ),
        sa.CheckConstraint("introduced_episode_num >= 1", name="ck_story_characters_intro_ep_pos"),
        sa.CheckConstraint(
            "died_episode_num IS NULL OR died_episode_num >= introduced_episode_num",
            name="ck_story_characters_death_ge_intro",
        ),
    )
    op.create_index("ix_story_characters_series_id", "story_characters", ["series_id"])

    op.create_table(
        "story_episodes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("series_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("episode_number", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("synopsis", sa.Text(), nullable=False),
        sa.Column("hook_premise", sa.Text(), nullable=False),
        sa.Column("cliffhanger_hook", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'OUTLINED'"),
        ),
        sa.Column("script_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("production_package_sha256", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "workspace_id", "series_id", "id", name="uq_story_episodes_ws_series_id"
        ),
        sa.UniqueConstraint(
            "workspace_id", "series_id", "episode_number", name="uq_story_episodes_ws_series_num"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "series_id"],
            ["story_series.workspace_id", "story_series.id"],
            ondelete="CASCADE",
            name="fk_story_episodes_series_ws",
        ),
        sa.CheckConstraint("episode_number >= 1", name="ck_story_episodes_num_pos"),
        sa.CheckConstraint(
            "status IN ('OUTLINED', 'SCRIPTED', 'VALIDATED', 'PRODUCED', 'PUBLISHED')",
            name="ck_story_episodes_status",
        ),
    )
    op.create_index("ix_story_episodes_series_id", "story_episodes", ["series_id"])

    op.create_table(
        "story_facts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("series_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("fact_key", sa.String(length=96), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column(
            "category",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'SECRET'"),
        ),
        sa.Column("is_secret", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "introduced_episode_num",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("revealed_to_audience_episode_num", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("workspace_id", "series_id", "id", name="uq_story_facts_ws_series_id"),
        sa.UniqueConstraint(
            "workspace_id", "series_id", "fact_key", name="uq_story_facts_ws_series_key"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "series_id"],
            ["story_series.workspace_id", "story_series.id"],
            ondelete="CASCADE",
            name="fk_story_facts_series_ws",
        ),
        sa.CheckConstraint(
            "category IN ('SECRET', 'CLUE', 'EVENT', 'RULE', 'LOCATION')",
            name="ck_story_facts_category",
        ),
        sa.CheckConstraint("introduced_episode_num >= 1", name="ck_story_facts_intro_ep_pos"),
        sa.CheckConstraint(
            "revealed_to_audience_episode_num IS NULL "
            "OR revealed_to_audience_episode_num >= introduced_episode_num",
            name="ck_story_facts_reveal_ge_intro",
        ),
    )
    op.create_index("ix_story_facts_series_id", "story_facts", ["series_id"])

    op.create_table(
        "character_knowledge_states",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("series_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("character_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("fact_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "epistemic_state",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'UNAWARE'"),
        ),
        sa.Column("learned_in_episode_num", sa.Integer(), nullable=False),
        sa.Column("source_note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "series_id",
            "character_id",
            "fact_id",
            "learned_in_episode_num",
            name="uq_char_knowledge_ws_series_char_fact_ep",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "series_id", "character_id"],
            [
                "story_characters.workspace_id",
                "story_characters.series_id",
                "story_characters.id",
            ],
            ondelete="CASCADE",
            name="fk_char_knowledge_char_ws_series",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "series_id", "fact_id"],
            ["story_facts.workspace_id", "story_facts.series_id", "story_facts.id"],
            ondelete="CASCADE",
            name="fk_char_knowledge_fact_ws_series",
        ),
        sa.CheckConstraint(
            "epistemic_state IN ('UNAWARE', 'SUSPECTS', 'KNOWS', 'BELIEVES_FALSEHOOD')",
            name="ck_char_knowledge_state",
        ),
        sa.CheckConstraint("learned_in_episode_num >= 1", name="ck_char_knowledge_ep_pos"),
    )
    op.create_index(
        "ix_char_knowledge_series_char",
        "character_knowledge_states",
        ["series_id", "character_id"],
    )
    op.create_index(
        "ix_char_knowledge_series_fact",
        "character_knowledge_states",
        ["series_id", "fact_id"],
    )

    op.create_table(
        "story_timeline_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("series_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("episode_number", sa.Integer(), nullable=False),
        sa.Column("sequence_order", sa.Integer(), nullable=False),
        sa.Column("in_world_timestamp", sa.String(length=64), nullable=False),
        sa.Column("location", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "involved_character_names",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "series_id",
            "episode_number",
            "sequence_order",
            name="uq_story_timeline_ws_series_ep_seq",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "series_id"],
            ["story_series.workspace_id", "story_series.id"],
            ondelete="CASCADE",
            name="fk_story_timeline_series_ws",
        ),
        sa.CheckConstraint("episode_number >= 1", name="ck_story_timeline_ep_pos"),
        sa.CheckConstraint("sequence_order >= 0", name="ck_story_timeline_seq_nonneg"),
    )
    op.create_index(
        "ix_story_timeline_series_ep",
        "story_timeline_events",
        ["series_id", "episode_number"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION set_fiction_updated_at()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = NOW();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_story_series_updated_at
        BEFORE UPDATE ON story_series
        FOR EACH ROW
        EXECUTE FUNCTION set_fiction_updated_at();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_story_episodes_updated_at
        BEFORE UPDATE ON story_episodes
        FOR EACH ROW
        EXECUTE FUNCTION set_fiction_updated_at();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_story_episodes_updated_at ON story_episodes;")
    op.execute("DROP TRIGGER IF EXISTS trg_story_series_updated_at ON story_series;")
    op.execute("DROP FUNCTION IF EXISTS set_fiction_updated_at();")
    op.drop_table("story_timeline_events")
    op.drop_table("character_knowledge_states")
    op.drop_table("story_facts")
    op.drop_table("story_episodes")
    op.drop_table("story_characters")
    op.drop_table("story_series")
