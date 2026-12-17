"""PostgreSQL 16 integration tests for PostgresStoryBibleRepository and composite Story Bible FKs."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from media_platform.db.models.core import Channel, Workspace
from media_platform.db.models.fiction import (
    CharacterRole,
    EpistemicState,
    FactCategory,
    StoryCharacter,
)
from media_platform.db.session import session_scope
from media_platform.engines.fiction import (
    CharacterKnowledgeEntry,
    CharacterProfile,
    EpisodeOutline,
    EpisodeScriptDraft,
    EpistemicMutation,
    PostgresStoryBibleRepository,
    ScriptBeat,
    SeasonArcPlan,
    StoryFactSpec,
    TimelineEventSpec,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with PostgreSQL 16 running to execute.",
    ),
]


def _make_arc() -> SeasonArcPlan:
    return SeasonArcPlan(
        series_slug="midnight-signal",
        series_title="Midnight Signal",
        premise="An acoustic engineer traces impossible midnight voicemails inside her apartment.",
        tone_guide="Claustrophobic analog thriller with concrete physical detail.",
        characters=(
            CharacterProfile(
                name="Maya",
                role=CharacterRole.PROTAGONIST,
                visual_signature="Charcoal raincoat and silver headphones",
            ),
            CharacterProfile(
                name="Julian",
                role=CharacterRole.ANTAGONIST,
                visual_signature="Slate trench coat and brass key ring",
            ),
        ),
        initial_facts=(
            StoryFactSpec(
                fact_key="basement_key_copied",
                summary="Julian cut a duplicate brass key to Maya's cellar.",
                category=FactCategory.SECRET,
                is_secret=True,
                introduced_episode_num=1,
            ),
        ),
        initial_knowledge=(
            CharacterKnowledgeEntry(
                character_name="Julian",
                fact_key="basement_key_copied",
                epistemic_state=EpistemicState.KNOWS,
                learned_in_episode_num=0,
                source_note="Pre-series baseline knowledge.",
            ),
        ),
        episodes=(
            EpisodeOutline(
                episode_number=1,
                title="Ep 1: The Signal",
                synopsis="Maya hears the first voicemail from her disconnected cellar line.",
                hook_premise="The dead phone rings at 2:14 AM.",
                cliffhanger_hook="The cellar latch turns from outside.",
                featured_characters=("Maya",),
                facts_to_reveal=("basement_key_copied",),
            ),
            EpisodeOutline(
                episode_number=2,
                title="Ep 2: The Shavings",
                synopsis="Maya inspects the brass dust beneath the deadbolt.",
                hook_premise="Fresh brass filings glitter on concrete.",
                cliffhanger_hook="Boot prints lead into the boiler crawlspace.",
                featured_characters=("Maya", "Julian"),
                facts_to_reveal=(),
            ),
        ),
    )


def test_postgres_story_bible_ep0_baseline_outline_fidelity_idempotency_and_tenant_fks(
    pg_session_factory: sessionmaker[Session],
) -> None:
    ws1, ws2 = uuid.uuid4(), uuid.uuid4()
    ch1 = uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add_all(
            [
                Workspace(id=ws1, slug=f"sb-ws1-{ws1.hex[:8]}", name="SB WS1"),
                Workspace(id=ws2, slug=f"sb-ws2-{ws2.hex[:8]}", name="SB WS2"),
            ]
        )
        session.flush()
        session.add(Channel(id=ch1, workspace_id=ws1, slug="thriller", name="Thriller"))

    repo = PostgresStoryBibleRepository(pg_session_factory)
    series_id = repo.create_series_from_arc(workspace_id=ws1, channel_id=ch1, arc=_make_arc())

    # Cross-workspace snapshot read fails closed
    with pytest.raises(LookupError):
        repo.load_snapshot(workspace_id=ws2, series_id=series_id, up_to_episode=0)

    # Episode-0 baseline knowledge and exact EpisodeOutline fields survive PostgreSQL round-trip
    snap0 = repo.load_snapshot(workspace_id=ws1, series_id=series_id, up_to_episode=0)
    assert snap0.get_character_knowledge("Julian", "basement_key_copied") == EpistemicState.KNOWS
    assert snap0.get_character_knowledge("Maya", "basement_key_copied") == EpistemicState.UNAWARE
    assert snap0.outlines[1].featured_characters == ("Maya",)
    assert snap0.outlines[1].facts_to_reveal == ("basement_key_copied",)

    # Commit Episode 1 mutations, then re-commit same timeline idempotently
    draft1 = EpisodeScriptDraft(
        episode_number=1,
        title="Ep 1: The Signal",
        hook_line="The dead phone on my desk recorded footsteps inside my locked hallway.",
        beats=(
            ScriptBeat(
                scene_index=0,
                narration_text="Beat zero narration text for testing persistence cleanly.",
                visual_prompt="Dim hallway with blinking red LED on dead landline.",
                characters_present=("Maya",),
            ),
            ScriptBeat(
                scene_index=1,
                narration_text="Beat one narration revealing brass filings beside the lock.",
                visual_prompt="Flashlight beam across steel bolt and brass filings.",
                characters_present=("Maya",),
            ),
            ScriptBeat(
                scene_index=2,
                narration_text="Beat two cliffhanger as the basement door latch rotates.",
                visual_prompt="Iron door handle turning slowly in dim light.",
                characters_present=("Maya", "Julian"),
            ),
        ),
        epistemic_mutations=(
            EpistemicMutation(
                character_name="Maya",
                fact_key="basement_key_copied",
                new_state=EpistemicState.SUSPECTS,
                revealed_in_scene_index=1,
                source_note="Found brass shavings.",
            ),
        ),
        timeline_events=(
            TimelineEventSpec(
                episode_number=1,
                sequence_order=0,
                in_world_timestamp="Night 1 - 02:14 AM",
                location="Basement Hallway",
                description="Maya finds brass filings under the latch.",
                involved_characters=("Maya",),
            ),
        ),
        publish_title="The Signal From Inside My Hallway (Ep 1)",
    )
    repo.commit_episode_mutations(
        workspace_id=ws1,
        series_id=series_id,
        draft=draft1,
        production_package_sha256="a" * 64,
    )
    # Re-commit must replace timeline cleanly instead of failing on unique constraint
    repo.commit_episode_mutations(
        workspace_id=ws1,
        series_id=series_id,
        draft=draft1,
        production_package_sha256="b" * 64,
    )

    snap1 = repo.load_snapshot(workspace_id=ws1, series_id=series_id, up_to_episode=1)
    assert snap1.get_character_knowledge("Maya", "basement_key_copied") == EpistemicState.SUSPECTS
    assert len(snap1.timeline_events) == 1

    # Composite FK blocks inserting a StoryCharacter in ws2 referencing ws1's series
    with pytest.raises(IntegrityError), session_scope(pg_session_factory) as session:
        session.add(
            StoryCharacter(
                workspace_id=ws2,
                series_id=series_id,
                name="Intruder",
                visual_signature="Dark silhouette",
            )
        )
