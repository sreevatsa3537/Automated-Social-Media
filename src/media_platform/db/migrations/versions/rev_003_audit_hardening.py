"""Audit hardening: versioned approval signatures + key rotation & Story Bible outline/epistemic fixes.

Revision ID: 003_audit_hardening
Revises: 002_fiction_story_bible
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "003_audit_hardening"
down_revision: str | Sequence[str] | None = "002_fiction_story_bible"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Approval signature versioning & key-rotation identifier
    op.add_column(
        "approval_records",
        sa.Column(
            "signing_key_id",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'primary'"),
        ),
    )
    op.add_column(
        "approval_records",
        sa.Column(
            "signature_version",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'v2'"),
        ),
    )
    op.create_check_constraint(
        "ck_approval_records_sig_version",
        "approval_records",
        "signature_version IN ('v1', 'v2')",
    )

    # 2. Persist EpisodeOutline featured_characters & facts_to_reveal faithfully in PostgreSQL
    op.add_column(
        "story_episodes",
        sa.Column(
            "featured_characters_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "story_episodes",
        sa.Column(
            "facts_to_reveal_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )

    # 3. Allow learned_in_episode_num = 0 for pre-series baseline epistemic knowledge
    op.drop_constraint(
        "ck_char_knowledge_ep_pos",
        "character_knowledge_states",
        type_="check",
    )
    op.create_check_constraint(
        "ck_char_knowledge_ep_nonneg",
        "character_knowledge_states",
        "learned_in_episode_num >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_char_knowledge_ep_nonneg",
        "character_knowledge_states",
        type_="check",
    )
    op.execute("DELETE FROM character_knowledge_states WHERE learned_in_episode_num = 0;")
    op.create_check_constraint(
        "ck_char_knowledge_ep_pos",
        "character_knowledge_states",
        "learned_in_episode_num >= 1",
    )

    op.drop_column("story_episodes", "facts_to_reveal_json")
    op.drop_column("story_episodes", "featured_characters_json")

    op.drop_constraint(
        "ck_approval_records_sig_version",
        "approval_records",
        type_="check",
    )
    op.drop_column("approval_records", "signature_version")
    op.drop_column("approval_records", "signing_key_id")
