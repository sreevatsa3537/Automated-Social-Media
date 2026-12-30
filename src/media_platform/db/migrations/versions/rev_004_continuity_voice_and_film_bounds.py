"""Persistent narrator identity, visual continuity bible, and <=300s film duration bounds.

Revision ID: 004_continuity_voice_and_film_bounds
Revises: 003_audit_hardening
Create Date: 2026-12-31
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "004_continuity_voice_and_film_bounds"
down_revision: str | Sequence[str] | None = "003_audit_hardening"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Persistent series-level narrator lock, visual continuity bible, and <=300s cap
    op.add_column(
        "story_series",
        sa.Column("narrator_tts_provider", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "story_series",
        sa.Column("narrator_tts_model", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "story_series",
        sa.Column("narrator_voice_profile_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "story_series",
        sa.Column("voice_seed", sa.Integer(), nullable=True),
    )
    op.add_column(
        "story_series",
        sa.Column("voice_instructions", sa.Text(), nullable=False, server_default=sa.text("''")),
    )
    op.add_column(
        "story_series",
        sa.Column(
            "visual_continuity_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "story_series",
        sa.Column(
            "max_film_duration_sec",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("300"),
        ),
    )
    op.create_check_constraint(
        "ck_story_series_max_film_dur_bounds",
        "story_series",
        "max_film_duration_sec >= 1 AND max_film_duration_sec <= 300",
    )
    op.create_check_constraint(
        "ck_story_series_voice_seed_nonneg",
        "story_series",
        "voice_seed IS NULL OR voice_seed >= 0",
    )

    # 2. Explicit per-episode visual continuity override and target duration (1..300s)
    op.add_column(
        "story_episodes",
        sa.Column(
            "visual_continuity_override_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "story_episodes",
        sa.Column(
            "target_duration_sec",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("60"),
        ),
    )
    op.create_check_constraint(
        "ck_story_episodes_target_dur_bounds",
        "story_episodes",
        "target_duration_sec >= 1 AND target_duration_sec <= 300",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_story_episodes_target_dur_bounds",
        "story_episodes",
        type_="check",
    )
    op.drop_column("story_episodes", "target_duration_sec")
    op.drop_column("story_episodes", "visual_continuity_override_json")

    op.drop_constraint(
        "ck_story_series_voice_seed_nonneg",
        "story_series",
        type_="check",
    )
    op.drop_constraint(
        "ck_story_series_max_film_dur_bounds",
        "story_series",
        type_="check",
    )
    op.drop_column("story_series", "max_film_duration_sec")
    op.drop_column("story_series", "visual_continuity_json")
    op.drop_column("story_series", "voice_instructions")
    op.drop_column("story_series", "voice_seed")
    op.drop_column("story_series", "narrator_voice_profile_id")
    op.drop_column("story_series", "narrator_tts_model")
    op.drop_column("story_series", "narrator_tts_provider")
