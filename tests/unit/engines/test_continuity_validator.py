"""Unit tests for Stage 1 DeterministicContinuityValidator (epistemic leaks, deaths, cliches)."""

from __future__ import annotations

import uuid

from media_platform.db.models.fiction import CharacterRole, EpistemicState, FactCategory
from media_platform.engines.fiction import (
    CharacterKnowledgeEntry,
    CharacterProfile,
    DeterministicContinuityValidator,
    EpisodeOutline,
    EpisodeScriptDraft,
    EpistemicMutation,
    ScriptBeat,
    StoryBibleSnapshot,
    StoryFactSpec,
)


def _make_snapshot(
    *,
    as_of_episode: int = 1,
    marcus_died_ep: int | None = None,
    maya_knows_key: bool = False,
) -> StoryBibleSnapshot:
    knowledge = [
        CharacterKnowledgeEntry(
            character_name="Julian",
            fact_key="basement_key_copied",
            epistemic_state=EpistemicState.KNOWS,
            learned_in_episode_num=1,
            source_note="Julian forged it.",
        )
    ]
    if maya_knows_key:
        knowledge.append(
            CharacterKnowledgeEntry(
                character_name="Maya",
                fact_key="basement_key_copied",
                epistemic_state=EpistemicState.KNOWS,
                learned_in_episode_num=1,
                source_note="Maya discovered it in Ep 1.",
            )
        )

    return StoryBibleSnapshot(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        series_id=uuid.uuid4(),
        series_slug="the-13th-voicemail",
        series_title="The 13th Voicemail",
        premise="An audio analyst receives voicemails from inside rooms she locked herself.",
        tone_guide="Grounded analog noir thriller.",
        total_planned_episodes=10,
        as_of_episode=as_of_episode,
        characters={
            "Maya": CharacterProfile(
                name="Maya",
                role=CharacterRole.PROTAGONIST,
                visual_signature="Woman in charcoal coat with studio headphones",
            ),
            "Julian": CharacterProfile(
                name="Julian",
                role=CharacterRole.ANTAGONIST,
                visual_signature="Tall landlord in wool trench coat holding brass keys",
            ),
            "Marcus": CharacterProfile(
                name="Marcus",
                role=CharacterRole.SUPPORTING,
                visual_signature="Missing brother in faded denim jacket",
                is_alive=marcus_died_ep is None,
                introduced_episode_num=1,
                died_episode_num=marcus_died_ep,
            ),
        },
        facts={
            "basement_key_copied": StoryFactSpec(
                fact_key="basement_key_copied",
                summary="Julian secretly copied Maya's basement key.",
                category=FactCategory.SECRET,
                is_secret=True,
                introduced_episode_num=1,
            )
        },
        knowledge_history=tuple(knowledge),
        outlines={
            2: EpisodeOutline(
                episode_number=2,
                title="Ep 2: The Deadbolt",
                synopsis="Maya inspects the deadbolt cylinder after the midnight call.",
                hook_premise="The radiator pipe echoes twice through the receiver.",
                cliffhanger_hook="The latch clicks open from the basement stairs.",
                featured_characters=("Maya", "Julian"),
            )
        },
        timeline_events=(),
    )


def _valid_draft(
    *,
    episode_number: int = 2,
    hook_line: str = "My brother's dead phone called again from inside my locked cellar.",
    beat1_narration: str = (
        "When I pointed my inspection lamp across the steel latch, fresh brass filings "
        "glittered on the concrete beside a torn receipt from Julian's hardware store. "
        "Someone had quietly cut a duplicate key to this door without tripping the alarm."
    ),
    beat2_narration: str = (
        "Then the voicemail audio spiked at sixty hertz—the exact hum of my basement "
        "breaker panel directly beneath my boots. The latch rotated half an inch from "
        "the outside, and the call timer kept counting upward in real time."
    ),
    beat1_refs: dict[str, tuple[str, ...]] | None = None,
    mutations: tuple[EpistemicMutation, ...] = (),
    beat1_chars: tuple[str, ...] = ("Maya",),
    beat1_flashback: bool = False,
) -> EpisodeScriptDraft:
    return EpisodeScriptDraft(
        episode_number=episode_number,
        title="Ep 2: The Deadbolt",
        hook_line=hook_line,
        beats=(
            ScriptBeat(
                scene_index=0,
                speaker="NARRATOR",
                narration_text=(
                    "At two fourteen in the morning, the disconnected landline on my desk "
                    "flashed red with a fresh recording stamped from inside my own hallway "
                    "while freezing rain battered the shutters."
                ),
                visual_prompt="Dim desk with red voicemail LED blinking in dark room.",
                target_duration_sec=10.0,
                characters_present=("Maya",),
            ),
            ScriptBeat(
                scene_index=1,
                speaker="Maya",
                narration_text=beat1_narration,
                visual_prompt="Flashlight beam illuminating fresh brass shavings under deadbolt.",
                target_duration_sec=14.0,
                characters_present=beat1_chars,
                facts_referenced_by_characters=beat1_refs or {},
                is_flashback=beat1_flashback,
            ),
            ScriptBeat(
                scene_index=2,
                speaker="NARRATOR",
                narration_text=beat2_narration,
                visual_prompt="Iron cellar door handle rotating slowly in low sodium light.",
                target_duration_sec=15.0,
                characters_present=("Maya", "Julian"),
            ),
        ),
        epistemic_mutations=mutations,
        publish_title="The Voicemail Came From Underneath My Floor (Ep 2)",
        publish_tags=("thriller", "shorts"),
    )


def test_clean_episode_passes_deterministic_validator() -> None:
    validator = DeterministicContinuityValidator()
    snapshot = _make_snapshot(maya_knows_key=True)
    draft = _valid_draft(beat1_refs={"Maya": ("basement_key_copied",)})

    report = validator.validate(snapshot=snapshot, draft=draft)
    assert report.passed is True
    assert report.violations == ()
    assert report.epistemic_checks_run == 1


def test_epistemic_leak_blocked_unless_learned_in_earlier_or_same_scene() -> None:
    validator = DeterministicContinuityValidator()
    snapshot = _make_snapshot(maya_knows_key=False)

    # Unaware Maya citing secret -> EPISTEMIC_LEAK
    leaky = _valid_draft(beat1_refs={"Maya": ("basement_key_copied",)})
    report_leaky = validator.validate(snapshot=snapshot, draft=leaky)
    assert report_leaky.passed is False
    assert any(v.code == "EPISTEMIC_LEAK" and v.scene_index == 1 for v in report_leaky.violations)

    # Learning in scene 2 does NOT excuse citing it earlier in scene 1!
    too_late_mutation = EpistemicMutation(
        character_name="Maya",
        fact_key="basement_key_copied",
        new_state=EpistemicState.KNOWS,
        revealed_in_scene_index=2,
        source_note="Learned too late in scene 2.",
    )
    report_late = validator.validate(
        snapshot=snapshot,
        draft=_valid_draft(
            beat1_refs={"Maya": ("basement_key_copied",)},
            mutations=(too_late_mutation,),
        ),
    )
    assert report_late.passed is False
    assert any(v.code == "EPISTEMIC_LEAK" for v in report_late.violations)

    # Learning in scene 1 allows Maya to reference it in scene 1
    same_scene_mutation = EpistemicMutation(
        character_name="Maya",
        fact_key="basement_key_copied",
        new_state=EpistemicState.SUSPECTS,
        revealed_in_scene_index=1,
        source_note="Maya finds brass filings and hardware store receipt.",
    )
    report_ok = validator.validate(
        snapshot=snapshot,
        draft=_valid_draft(
            beat1_refs={"Maya": ("basement_key_copied",)},
            mutations=(same_scene_mutation,),
        ),
    )
    assert report_ok.passed is True


def test_dead_character_blocked_live_but_allowed_in_flashback() -> None:
    validator = DeterministicContinuityValidator()
    snapshot = _make_snapshot(as_of_episode=1, marcus_died_ep=1)

    live_dead = _valid_draft(episode_number=2, beat1_chars=("Maya", "Marcus"), beat1_flashback=False)
    report_bad = validator.validate(snapshot=snapshot, draft=live_dead)
    assert report_bad.passed is False
    assert any(v.code == "DEAD_CHARACTER_APPEARANCE" for v in report_bad.violations)

    flashback_dead = _valid_draft(
        episode_number=2, beat1_chars=("Maya", "Marcus"), beat1_flashback=True
    )
    report_ok = validator.validate(snapshot=snapshot, draft=flashback_dead)
    assert report_ok.passed is True


def test_cliches_weak_hooks_and_generic_outros_are_rejected() -> None:
    validator = DeterministicContinuityValidator()
    snapshot = _make_snapshot()

    bad = _valid_draft(
        hook_line="Welcome back to another spooky mystery about a basement door.",
        beat1_narration=(
            "A shiver down my spine made my blood ran cold when I checked the lock "
            "and inspected the rusty hinges in the concrete stairwell without making a sound "
            "as midnight traffic rumbled past the narrow frosted cellar window."
        ),
        beat2_narration=(
            "The basement door swung open toward the empty stairwell as the recording cut out. "
            "Thanks for watching, like and subscribe and comment below for part three of the story!"
        ),
    )
    report = validator.validate(snapshot=snapshot, draft=bad)
    codes = {v.code for v in report.violations}
    assert report.passed is False
    assert "WEAK_HOOK_OPENING" in codes
    assert "CLICHE_DETECTED" in codes
    assert "GENERIC_OUTRO_DETECTED" in codes
    assert "shiver down spine" in report.cliche_hits
    assert "blood ran cold" in report.cliche_hits
