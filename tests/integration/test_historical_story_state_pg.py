"""PostgreSQL 16 integration tests for Commit 4A.1 cross-episode Story Bible hydration parity."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy.orm import Session, sessionmaker

from media_platform.db.models.core import Channel, Workspace
from media_platform.db.models.fiction import CharacterRole, EpistemicState, FactCategory
from media_platform.db.session import session_scope
from media_platform.engines.fiction import (
    CharacterKnowledgeEntry,
    CharacterProfile,
    DeterministicContinuityValidator,
    EpisodeOutline,
    EpisodeScriptDraft,
    EpistemicMutation,
    InMemoryStoryBibleRepository,
    PostgresStoryBibleRepository,
    PropRecord,
    PropStateChange,
    ScriptBeat,
    SeasonArcPlan,
    StoryFactSpec,
    ValidatorConfig,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with PostgreSQL 16 running to execute.",
    ),
]


def _make_parity_arc() -> SeasonArcPlan:
    return SeasonArcPlan(
        series_slug="pg-parity-cellar",
        series_title="PG Parity Cellar",
        premise="An acoustic tech traces a recurring rotary telephone across three episodes.",
        tone_guide="Grounded enclosed procedural thriller.",
        characters=(
            CharacterProfile(
                name="Maya",
                role=CharacterRole.PROTAGONIST,
                voice_id="prof_maya_pg",
                visual_signature="Woman in charcoal raincoat",
                introduced_episode_num=1,
            ),
            CharacterProfile(
                name="Julian",
                role=CharacterRole.ANTAGONIST,
                voice_id="prof_julian_pg",
                visual_signature="Man in slate trench coat",
                introduced_episode_num=1,
            ),
            CharacterProfile(
                name="Elena",
                role=CharacterRole.SUPPORTING,
                voice_id="prof_elena_pg",
                visual_signature="Detective in navy coat",
                introduced_episode_num=3,
            ),
        ),
        initial_facts=(
            StoryFactSpec(
                fact_key="base_key_secret",
                summary="Julian copied the cellar key before Episode 1.",
                category=FactCategory.SECRET,
                introduced_episode_num=1,
            ),
            StoryFactSpec(
                fact_key="ep3_secret",
                summary="Elena installed the attic junction box.",
                category=FactCategory.SECRET,
                introduced_episode_num=3,
            ),
        ),
        initial_knowledge=(
            CharacterKnowledgeEntry(
                character_name="Julian",
                fact_key="base_key_secret",
                epistemic_state=EpistemicState.KNOWS,
                learned_in_episode_num=0,
            ),
        ),
        episodes=(
            EpisodeOutline(
                episode_number=1,
                title="Ep 1: The Phone",
                synopsis="Maya discovers the phone and Julian dies beside the breaker box.",
                hook_premise="The dead rotary phone rings at 2:14 AM.",
                cliffhanger_hook="Julian collapses beside the breaker panel.",
                featured_characters=("Maya", "Julian"),
            ),
            EpisodeOutline(
                episode_number=2,
                title="Ep 2: The Tag",
                synopsis="Maya pays off the red tag clue using the lifted rotary handset.",
                hook_premise="The lifted handset hums with sixty-hertz static.",
                cliffhanger_hook="Footsteps pause above the locked door.",
                featured_characters=("Maya",),
            ),
            EpisodeOutline(
                episode_number=3,
                title="Ep 3: Elena Arrives",
                synopsis="Detective Elena enters the sealed basement investigation.",
                hook_premise="Elena arrives before anyone called the precinct.",
                cliffhanger_hook="Elena opens the hidden junction box.",
                featured_characters=("Maya", "Elena"),
            ),
        ),
    )


def _make_ep1() -> EpisodeScriptDraft:
    return EpisodeScriptDraft(
        episode_number=1,
        title="Ep 1: The Phone",
        hook_line="The disconnected rotary phone rang beneath the cellar stairs at two fourteen AM.",
        protagonist_goal="Trace the ringing phone inside the locked cellar.",
        personal_stakes="The exit door is bolted and her inhaler is upstairs.",
        initial_props=(
            PropRecord(
                prop_id="rotary_telephone",
                description="dusty black rotary telephone",
                location_id="basement_room",
                state="intact on floor",
                holder=None,
            ),
        ),
        beats=(
            ScriptBeat(
                scene_index=0,
                narration_text=" ".join(["cellar"] * 35),
                visual_prompt="Dusty black rotary telephone beneath wooden cellar stairs",
                characters_present=("Maya",),
                narrative_function="hook_anomaly",
                protagonist_objective="Inspect the ringing phone cord",
                action="Maya kneels beside the stairs and spots a red cord tag",
                information_revealed="A faded red tag marks the spliced cord",
                consequence="Maya reaches for the handset",
                clue_setup_keys=("red_cord_tag",),
            ),
            ScriptBeat(
                scene_index=1,
                narration_text=" ".join(["handset"] * 35),
                visual_prompt="Maya holding rotary handset in stairwell alcove",
                characters_present=("Maya", "Julian"),
                narrative_function="escalation",
                action="Maya pulls the rotary telephone into the alcove",
                information_revealed="Julian is hiding beside the breaker panel",
                cause_from_previous_beat="Spotting the red tag led Maya to lift the handset",
                consequence="Julian lunges toward the exposed breaker conduit",
                prop_changes=(
                    PropStateChange(
                        prop_id="rotary_telephone",
                        new_state="handset lifted",
                        new_location_id="stairwell_alcove",
                        new_holder="Maya",
                        reason="Maya carried the rotary telephone into the stairwell alcove",
                    ),
                ),
            ),
            ScriptBeat(
                scene_index=2,
                narration_text=" ".join(["breaker"] * 35),
                visual_prompt="Electrical arc flashing beside concrete breaker panel",
                characters_present=("Maya", "Julian"),
                narrative_function="consequence",
                action="Maya recovers a receipt after Julian collapses",
                information_revealed="Julian carried a key-copy receipt",
                cause_from_previous_beat="Julian lunging at the wet conduit triggered an arc",
                consequence="Maya keeps the receipt as evidence",
            ),
        ),
        new_facts=(
            StoryFactSpec(
                fact_key="ep1_receipt",
                summary="Julian carried a hardware store receipt for a brass key.",
                category=FactCategory.CLUE,
                introduced_episode_num=1,
            ),
        ),
        epistemic_mutations=(
            EpistemicMutation(
                character_name="Maya",
                fact_key="ep1_receipt",
                new_state=EpistemicState.KNOWS,
                revealed_in_scene_index=2,
                source_note="Recovered from Julian's coat.",
            ),
        ),
        character_deaths=("Julian",),
        publish_title="The Rotary Phone Beneath the Stairs (Ep 1)",
    )


def _make_ep2() -> EpisodeScriptDraft:
    return EpisodeScriptDraft(
        episode_number=2,
        title="Ep 2: The Tag",
        hook_line="The lifted rotary handset hummed with sixty-hertz basement static.",
        protagonist_goal="Identify the upstairs accomplice.",
        personal_stakes="The accomplice still holds the outer padlock key.",
        beats=(
            ScriptBeat(
                scene_index=0,
                narration_text=" ".join(["alcove"] * 35),
                visual_prompt="Maya holding rotary telephone beside hardware receipt",
                characters_present=("Maya",),
                facts_referenced_by_characters={"Maya": ("ep1_receipt",)},
                narrative_function="setup",
                protagonist_objective="Trace the spliced cord",
                action="Maya traces the cord to the junction box",
                information_revealed="The cord climbs into the ceiling joists",
                consequence="Maya tests the rotary dial",
            ),
            ScriptBeat(
                scene_index=1,
                narration_text=" ".join(["chime"] * 35),
                visual_prompt="Maya spinning rotary dial in dim concrete cellar",
                characters_present=("Maya",),
                narrative_function="discovery",
                action="Maya dials the rotary telephone to trigger the upstairs chime",
                information_revealed="An extension chimes above the cellar",
                cause_from_previous_beat="Tracing the cord led Maya to test the rotary dial",
                consequence="Maya checks the conduit number against the red tag",
                prop_changes=(
                    PropStateChange(
                        prop_id="rotary_telephone",
                        new_state="dialed redial",
                        reason="Maya tested the rotary dial to locate the paired extension",
                    ),
                ),
            ),
            ScriptBeat(
                scene_index=2,
                narration_text=" ".join(["conduit"] * 35),
                visual_prompt="Flashlight beam on red tag beside stamped 3B conduit",
                characters_present=("Maya",),
                narrative_function="reversal",
                action="Maya matches the Episode 1 red cord tag to apartment 3B",
                information_revealed="Apartment 3B shares the spliced basement line",
                cause_from_previous_beat="Hearing the upstairs chime drove Maya to check the tag",
                consequence="Maya prepares for the upstairs accomplice",
                clue_payoff_keys=("red_cord_tag",),
            ),
        ),
        publish_title="The Red Cord Tag Matched 3B (Ep 2)",
    )


def test_postgres_and_in_memory_story_bible_historical_hydration_parity(
    pg_session_factory: sessionmaker[Session],
) -> None:
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"hist-ws-{ws_id.hex[:8]}", name="Hist WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    arc = _make_parity_arc()
    pg_repo = PostgresStoryBibleRepository(pg_session_factory)
    mem_repo = InMemoryStoryBibleRepository()
    pg_sid = pg_repo.create_series_from_arc(workspace_id=ws_id, channel_id=ch_id, arc=arc)
    mem_sid = mem_repo.create_series_from_arc(workspace_id=ws_id, channel_id=ch_id, arc=arc)

    ep1 = _make_ep1()
    ep2 = _make_ep2()
    pg_repo.commit_episode_mutations(
        workspace_id=ws_id, series_id=pg_sid, draft=ep1, production_package_sha256="a" * 64
    )
    mem_repo.commit_episode_mutations(
        workspace_id=ws_id, series_id=mem_sid, draft=ep1, production_package_sha256="a" * 64
    )

    validator = DeterministicContinuityValidator(
        ValidatorConfig.for_target_duration(60, max_duration_sec=300, strict_causal_validation=True)
    )

    # Verify exact parity at up_to_episode=0 (retroactive Ep 1) and up_to_episode=1 (entering Ep 2)
    for cutoff in (0, 1):
        pg_snap = pg_repo.load_snapshot(workspace_id=ws_id, series_id=pg_sid, up_to_episode=cutoff)
        mem_snap = mem_repo.load_snapshot(
            workspace_id=ws_id, series_id=mem_sid, up_to_episode=cutoff
        )
        assert pg_snap.characters == mem_snap.characters
        assert pg_snap.facts == mem_snap.facts
        assert pg_snap.knowledge_history == mem_snap.knowledge_history
        assert pg_snap.active_props == mem_snap.active_props
        assert pg_snap.historical_clues == mem_snap.historical_clues

    pg_ep2_snap = pg_repo.load_snapshot(workspace_id=ws_id, series_id=pg_sid, up_to_episode=1)
    assert validator.validate(snapshot=pg_ep2_snap, draft=ep2).passed is True

    pg_repo.commit_episode_mutations(
        workspace_id=ws_id, series_id=pg_sid, draft=ep2, production_package_sha256="b" * 64
    )
    mem_repo.commit_episode_mutations(
        workspace_id=ws_id, series_id=mem_sid, draft=ep2, production_package_sha256="b" * 64
    )

    pg_ep3_snap = pg_repo.load_snapshot(workspace_id=ws_id, series_id=pg_sid, up_to_episode=2)
    mem_ep3_snap = mem_repo.load_snapshot(workspace_id=ws_id, series_id=mem_sid, up_to_episode=2)
    assert pg_ep3_snap.characters == mem_ep3_snap.characters
    assert "Elena" in pg_ep3_snap.characters
    assert pg_ep3_snap.active_props == mem_ep3_snap.active_props
    assert pg_ep3_snap.active_props["rotary_telephone"].state == "dialed redial"
    assert pg_ep3_snap.historical_clues == mem_ep3_snap.historical_clues
    assert pg_ep3_snap.historical_clues["red_cord_tag"].paid_off is True
