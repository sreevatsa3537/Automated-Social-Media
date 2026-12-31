"""Unit tests for Commit 4A.1: cross-episode Story Bible hydration and validator hardening."""

from __future__ import annotations

import uuid

from media_platform.contracts import (
    ProductionPackageV1,
    ProductionPackageV2,
    VisualContinuitySpec,
)
from media_platform.db.models.fiction import CharacterRole, EpistemicState, FactCategory
from media_platform.engines.fiction import (
    CharacterKnowledgeEntry,
    CharacterProfile,
    DeterministicContinuityValidator,
    EpisodeOutline,
    EpisodeScriptDraft,
    EpistemicMutation,
    InMemoryStoryBibleRepository,
    PropRecord,
    PropStateChange,
    ScriptBeat,
    SeasonArcPlan,
    StoryFactSpec,
    ValidatorConfig,
    compile_production_package,
)


def _cellar_bible() -> VisualContinuitySpec:
    return VisualContinuitySpec(
        primary_location_id="cellar_storage_room",
        primary_location_description="Windowless concrete cellar with bolted iron exit door",
        environment_type="interior",
        time_of_day="night",
        lighting_palette="deep charcoal shadows, narrow cold LED flashlight beam",
        color_grade="desaturated 35mm analog noir",
        cinematic_style_anchor="claustrophobic nocturnal thriller",
        character_visual_signatures={
            "Maya": "Woman in damp charcoal raincoat",
            "Julian": "Tall man in slate trench coat",
            "Elena": "Detective in navy wool overcoat",
        },
    )


def _multi_episode_arc(*, with_bible: bool = True) -> SeasonArcPlan:
    return SeasonArcPlan(
        series_slug="cross-ep-cellar",
        series_title="Cross-Episode Cellar",
        premise="An acoustic engineer uncovers a multi-episode conspiracy inside her apartment.",
        tone_guide="Grounded claustrophobic procedural thriller.",
        characters=(
            CharacterProfile(
                name="Maya",
                role=CharacterRole.PROTAGONIST,
                voice_id="prof_maya_01",
                visual_signature="Woman in damp charcoal raincoat",
                introduced_episode_num=1,
            ),
            CharacterProfile(
                name="Julian",
                role=CharacterRole.ANTAGONIST,
                voice_id="prof_julian_01",
                visual_signature="Tall man in slate trench coat",
                introduced_episode_num=1,
            ),
            CharacterProfile(
                name="Elena",
                role=CharacterRole.SUPPORTING,
                voice_id="prof_elena_01",
                visual_signature="Detective in navy wool overcoat",
                introduced_episode_num=3,
            ),
        ),
        initial_facts=(
            StoryFactSpec(
                fact_key="ep1_base_secret",
                summary="Julian copied Maya's spare cellar padlock key before Episode 1.",
                category=FactCategory.SECRET,
                introduced_episode_num=1,
            ),
            StoryFactSpec(
                fact_key="ep3_future_secret",
                summary="Elena secretly funded the building surveillance wiring.",
                category=FactCategory.SECRET,
                introduced_episode_num=3,
            ),
        ),
        initial_knowledge=(
            CharacterKnowledgeEntry(
                character_name="Julian",
                fact_key="ep1_base_secret",
                epistemic_state=EpistemicState.KNOWS,
                learned_in_episode_num=0,
            ),
        ),
        episodes=(
            EpisodeOutline(
                episode_number=1,
                title="Ep 1: The Rotary Phone",
                synopsis="Maya discovers the ringing rotary telephone beneath the cellar stairs.",
                hook_premise="A disconnected telephone rings at 2:14 AM.",
                cliffhanger_hook="Julian collapses behind the iron door.",
                featured_characters=("Maya", "Julian"),
                target_duration_sec=60,
            ),
            EpisodeOutline(
                episode_number=2,
                title="Ep 2: The Lifted Handset",
                synopsis="Maya inspects the lifted rotary phone and pays off the Episode 1 clue.",
                hook_premise="The lifted handset still hums with sixty-hertz static.",
                cliffhanger_hook="A second door unlocks overhead.",
                featured_characters=("Maya",),
                target_duration_sec=60,
            ),
            EpisodeOutline(
                episode_number=3,
                title="Ep 3: Detective Elena",
                synopsis="Detective Elena arrives to inspect the sealed cellar evidence.",
                hook_premise="Elena arrives before anyone called the precinct.",
                cliffhanger_hook="Elena already knows the hidden breaker code.",
                featured_characters=("Maya", "Elena"),
                target_duration_sec=60,
            ),
        ),
        visual_continuity=_cellar_bible() if with_bible else None,
        max_film_duration_sec=300,
    )


def _ep1_draft(*, kill_julian: bool = True, destroy_phone: bool = False) -> EpisodeScriptDraft:
    phone_new_state = "smashed and destroyed" if destroy_phone else "handset lifted"
    return EpisodeScriptDraft(
        episode_number=1,
        title="Ep 1: The Rotary Phone",
        hook_line="The disconnected basement rotary phone rang once beneath the wooden stairs.",
        protagonist_goal="Trace who wired the disconnected basement telephone.",
        personal_stakes="The cellar deadbolt is shut and her inhaler is upstairs.",
        target_duration_sec=60,
        initial_props=(
            PropRecord(
                prop_id="rotary_telephone",
                description="dusty black rotary telephone",
                location_id="cellar_storage_room",
                state="intact on floor",
                holder=None,
                introduced_scene_index=0,
            ),
        ),
        beats=(
            ScriptBeat(
                scene_index=0,
                narration_text=(
                    "At two fourteen AM, Maya stepped into the locked concrete basement and "
                    "spotted a dusty black rotary telephone ringing beneath the wooden steps "
                    "while a red tag dangled from the frayed cord beside the baseboard."
                ),
                visual_prompt="Dusty black rotary telephone glowing under flashlight beneath stairs",
                characters_present=("Maya",),
                narrative_function="hook_anomaly",
                protagonist_objective="Find the source of the midnight ring",
                action="Maya kneels beside the stairs and inspects the frayed telephone cord",
                information_revealed="A faded red tag is knotted around the spliced cord",
                consequence="Maya reaches for the ringing rotary receiver",
                location_id="cellar_storage_room",
                environment_type="interior",
                time_of_day="night",
                clue_setup_keys=("red_cord_tag",),
            ),
            ScriptBeat(
                scene_index=1,
                narration_text=(
                    "Lifting the cold receiver off the cradle, Maya heard the sixty-hertz hum "
                    "of the basement breaker box echoing live from behind the metal shelves "
                    "while Julian stepped out of the dark stairwell corner."
                ),
                visual_prompt="Maya holding black rotary handset inside dark concrete cellar",
                characters_present=("Maya", "Julian"),
                narrative_function="escalation",
                protagonist_objective="Confront Julian about the spliced phone line",
                action="Maya lifts the rotary handset and aims her flashlight at Julian",
                information_revealed="The call originates from inside the same basement room",
                cause_from_previous_beat="Inspecting the frayed cord prompted Maya to answer it",
                consequence="Julian lunges toward the breaker switch in the corner",
                location_id="cellar_storage_room",
                environment_type="interior",
                time_of_day="night",
                prop_changes=(
                    PropStateChange(
                        prop_id="rotary_telephone",
                        new_state=phone_new_state,
                        new_location_id="stairwell_alcove",
                        new_holder="Maya",
                        reason="Maya pulled the rotary telephone into the stairwell alcove",
                    ),
                ),
                clue_setup_keys=("breaker_hum_60hz",),
            ),
            ScriptBeat(
                scene_index=2,
                narration_text=(
                    "When Julian grabbed the exposed copper conduit beside the panel, a bright "
                    "blue arc flashed across the concrete wall and dropped him motionless on "
                    "the floor while the red cord tag burned into Maya's memory."
                ),
                visual_prompt="Blue electrical arc flashing beside concrete breaker panel in dark",
                characters_present=("Maya", "Julian"),
                narrative_function="consequence",
                protagonist_objective="Survive the dark basement after the breaker trips",
                action="Maya shields her eyes as Julian collapses beside the breaker box",
                information_revealed="Julian's pocket drops a hardware receipt for brass keys",
                cause_from_previous_beat="Julian lunging for the wet breaker switch triggered a short",
                consequence="Maya recovers the receipt and prepares to inspect the lock",
                location_id="cellar_storage_room",
                environment_type="interior",
                time_of_day="night",
            ),
        ),
        new_facts=(
            StoryFactSpec(
                fact_key="ep1_hardware_receipt",
                summary="Julian carried a hardware store receipt for a duplicate brass key.",
                category=FactCategory.CLUE,
                introduced_episode_num=1,
            ),
        ),
        epistemic_mutations=(
            EpistemicMutation(
                character_name="Maya",
                fact_key="ep1_hardware_receipt",
                new_state=EpistemicState.KNOWS,
                revealed_in_scene_index=2,
                source_note="Maya picked up the receipt from Julian's coat.",
            ),
        ),
        character_deaths=("Julian",) if kill_julian else (),
        publish_title="The Rotary Phone Beneath the Basement Stairs (Ep 1)",
    )


def _ep2_draft(
    *,
    redeclare_phone: bool = False,
    same_beat_clue: bool = False,
    include_live_julian: bool = False,
    mutate_phone: bool = True,
    flashback_phone_mutation: bool = False,
    generic_cause: bool = False,
) -> EpisodeScriptDraft:
    init_props = (
        (
            PropRecord(
                prop_id="rotary_telephone",
                description="dusty black rotary telephone",
                location_id="cellar_storage_room",
                state="intact on floor",
                holder=None,
            ),
        )
        if redeclare_phone
        else ()
    )
    beat1_chars = ("Maya", "Julian") if include_live_julian else ("Maya",)
    beat1_props = (
        (
            PropStateChange(
                prop_id="rotary_telephone",
                new_state="dialed redial",
                reason="Maya presses the rotary dial to trace the last local extension",
            ),
        )
        if mutate_phone
        else ()
    )
    beat2_setups = ("same_beat_clue",) if same_beat_clue else ()
    beat2_payoffs = ("same_beat_clue",) if same_beat_clue else ("red_cord_tag",)

    return EpisodeScriptDraft(
        episode_number=2,
        title="Ep 2: The Lifted Handset",
        hook_line="The lifted rotary handset still hummed with sixty-hertz basement static.",
        protagonist_goal="Trace who else shares the basement phone extension.",
        personal_stakes="Whoever wired the line still holds the outer padlock key.",
        target_duration_sec=60,
        initial_props=init_props,
        beats=(
            ScriptBeat(
                scene_index=0,
                narration_text=(
                    "Hours after the breaker tripped, Maya knelt in the stairwell alcove "
                    "holding the rotary telephone while examining Julian's hardware receipt "
                    "beneath her dim flashlight beam in the quiet concrete cellar."
                ),
                visual_prompt="Maya in stairwell alcove holding black rotary telephone and receipt",
                characters_present=("Maya",),
                facts_referenced_by_characters={"Maya": ("ep1_hardware_receipt",)},
                narrative_function="setup",
                protagonist_objective="Verify where the spliced phone cord terminates",
                action="Maya traces the rotary phone cord into the stairwell alcove wall",
                information_revealed="The cord leads into a concealed junction box",
                consequence="Maya tests the rotary dial to trigger the paired buzzer",
                location_id="cellar_storage_room",
                environment_type="interior",
                time_of_day="night",
            ),
            ScriptBeat(
                scene_index=1,
                narration_text=(
                    "Spinning the cold brass dial once, Maya heard a muffled chime directly "
                    "above the concrete ceiling joists while dust drifted down onto her dark "
                    "raincoat beside the stairwell alcove."
                ),
                visual_prompt="Close-up of Maya's hand spinning black rotary dial in low light",
                characters_present=beat1_chars,
                is_flashback=flashback_phone_mutation,
                narrative_function="discovery",
                protagonist_objective="Locate the paired extension inside the building",
                action="Maya dials the rotary telephone and listens to the overhead chime",
                information_revealed="A second extension sits directly above the cellar",
                cause_from_previous_beat=(
                    "continues"
                    if generic_cause
                    else "Tracing the junction cord led Maya to test the rotary dial"
                ),
                consequence="Maya compares the faded red tag to the apartment mailbox numbers",
                location_id="cellar_storage_room",
                environment_type="interior",
                time_of_day="night",
                prop_changes=beat1_props,
            ),
            ScriptBeat(
                scene_index=2,
                narration_text=(
                    "Matching the faded red cord tag from Episode 1 against the stamped brass "
                    "panel proved the spliced line belonged to apartment three B overhead as "
                    "footsteps paused directly above the locked cellar door."
                ),
                visual_prompt="Flashlight illuminating faded red tag beside stamped 3B conduit",
                characters_present=("Maya",),
                narrative_function="reversal",
                protagonist_objective="Identify the accomplice before the door opens",
                action="Maya holds the red cord tag next to the conduit stamp",
                information_revealed="The red tag matches the upstairs tenant conduit",
                cause_from_previous_beat="Hearing the overhead chime drove Maya to check the tag",
                consequence="Maya realizes Julian had a living accomplice upstairs",
                location_id="cellar_storage_room",
                environment_type="interior",
                time_of_day="night",
                clue_setup_keys=beat2_setups,
                clue_payoff_keys=beat2_payoffs,
            ),
        ),
        publish_title="The Red Cord Tag Matched Apartment 3B (Ep 2)",
    )


def test_cross_episode_hydration_character_boundaries_fact_visibility_and_prop_clue_replay() -> None:
    repo = InMemoryStoryBibleRepository()
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    sid = repo.create_series_from_arc(
        workspace_id=ws_id,
        channel_id=ch_id,
        arc=_multi_episode_arc(with_bible=True),
    )

    # 1. Entering Episode 1 (up_to_episode=0):
    #    - Elena (introduced Ep 3) MUST be excluded
    #    - ep3_future_secret (introduced Ep 3) MUST be excluded
    snap_ep1 = repo.load_snapshot(workspace_id=ws_id, series_id=sid, up_to_episode=0)
    assert "Maya" in snap_ep1.characters
    assert "Julian" in snap_ep1.characters
    assert "Elena" not in snap_ep1.characters
    assert "ep1_base_secret" in snap_ep1.facts
    assert "ep3_future_secret" not in snap_ep1.facts
    assert snap_ep1.active_props == {}
    assert snap_ep1.historical_clues == {}

    validator = DeterministicContinuityValidator(
        ValidatorConfig.for_target_duration(60, max_duration_sec=300, strict_causal_validation=True)
    )
    draft1 = _ep1_draft(kill_julian=True, destroy_phone=False)
    rep1 = validator.validate(snapshot=snap_ep1, draft=draft1)
    assert rep1.passed is True, rep1.violations

    repo.commit_episode_mutations(
        workspace_id=ws_id,
        series_id=sid,
        draft=draft1,
        production_package_sha256="1" * 64,
    )

    # 2. Retroactive snapshot entering Episode 1 (up_to_episode=0) after Ep 1 committed:
    #    - Julian died in Ep 1 -> MUST still be alive when entering Ep 1!
    #    - Ep 1's new fact MUST NOT leak into Ep 1's historical snapshot!
    snap_ep1_after = repo.load_snapshot(workspace_id=ws_id, series_id=sid, up_to_episode=0)
    assert snap_ep1_after.characters["Julian"].is_alive is True
    assert snap_ep1_after.characters["Julian"].died_episode_num is None
    assert snap_ep1_after.is_character_alive_entering_episode("Julian", 1) is True
    assert "ep1_hardware_receipt" not in snap_ep1_after.facts

    # 3. Entering Episode 2 (up_to_episode=1):
    #    - Julian is DEAD (died in Ep 1)
    #    - Elena (introduced Ep 3) is still excluded
    #    - rotary_telephone hydrated with exact state/location/holder from Ep 1
    #    - red_cord_tag and breaker_hum_60hz clues hydrated from Ep 1
    snap_ep2 = repo.load_snapshot(workspace_id=ws_id, series_id=sid, up_to_episode=1)
    assert snap_ep2.characters["Julian"].is_alive is False
    assert snap_ep2.characters["Julian"].died_episode_num == 1
    assert snap_ep2.is_character_alive_entering_episode("Julian", 2) is False
    assert "Elena" not in snap_ep2.characters
    assert "ep1_hardware_receipt" in snap_ep2.facts
    assert "ep3_future_secret" not in snap_ep2.facts
    assert snap_ep2.get_character_knowledge("Maya", "ep1_hardware_receipt") == EpistemicState.KNOWS

    phone = snap_ep2.active_props["rotary_telephone"]
    assert phone.state == "handset lifted"
    assert phone.location_id == "stairwell_alcove"
    assert phone.holder == "Maya"
    assert phone.introduced_episode_num == 1
    assert phone.last_changed_episode_num == 1
    assert phone.last_changed_scene_index == 1

    assert "red_cord_tag" in snap_ep2.historical_clues
    assert snap_ep2.historical_clues["red_cord_tag"].setup_episode_num == 1
    assert snap_ep2.historical_clues["red_cord_tag"].setup_scene_index == 0
    assert snap_ep2.historical_clues["red_cord_tag"].paid_off is False

    # 4. Valid Ep 2 pays off Ep 1's clue and mutates hydrated prop WITHOUT redeclaring it
    draft2_ok = _ep2_draft()
    rep2_ok = validator.validate(snapshot=snap_ep2, draft=draft2_ok)
    assert rep2_ok.passed is True, rep2_ok.violations

    # Compiled ProductionPackageV2 carries hydrated prop into scene continuity metadata
    pkg2 = compile_production_package(snapshot=snap_ep2, draft=draft2_ok)
    assert isinstance(pkg2, ProductionPackageV2)
    assert pkg2.scenes[0].continuity is not None
    assert any(p.prop_id == "rotary_telephone" for p in pkg2.scenes[0].continuity.prop_states)

    # 5. Entering Episode 3 (up_to_episode=2) after Ep 2 commits: Elena now visible, clue paid off
    repo.commit_episode_mutations(
        workspace_id=ws_id,
        series_id=sid,
        draft=draft2_ok,
        production_package_sha256="2" * 64,
    )
    snap_ep3 = repo.load_snapshot(workspace_id=ws_id, series_id=sid, up_to_episode=2)
    assert "Elena" in snap_ep3.characters
    assert snap_ep3.characters["Elena"].voice_id == "prof_elena_01"
    assert snap_ep3.historical_clues["red_cord_tag"].paid_off is True
    assert snap_ep3.historical_clues["red_cord_tag"].paid_off_episode_num == 2
    assert snap_ep3.historical_clues["red_cord_tag"].paid_off_scene_index == 2
    assert snap_ep3.active_props["rotary_telephone"].state == "dialed redial"


def test_validator_rejects_same_beat_clue_reintroduced_prop_destroyed_prop_and_generic_cause() -> None:
    repo = InMemoryStoryBibleRepository()
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    sid = repo.create_series_from_arc(
        workspace_id=ws_id,
        channel_id=ch_id,
        arc=_multi_episode_arc(with_bible=True),
    )
    # Commit Ep 1 with destroyed phone and dead Julian
    repo.commit_episode_mutations(
        workspace_id=ws_id,
        series_id=sid,
        draft=_ep1_draft(kill_julian=True, destroy_phone=True),
        production_package_sha256="3" * 64,
    )
    snap_ep2 = repo.load_snapshot(workspace_id=ws_id, series_id=sid, up_to_episode=1)
    assert snap_ep2.active_props["rotary_telephone"].is_removed_or_destroyed is True

    validator = DeterministicContinuityValidator(
        ValidatorConfig.for_target_duration(60, max_duration_sec=300, strict_causal_validation=True)
    )
    bad_ep2 = _ep2_draft(
        redeclare_phone=True,
        same_beat_clue=True,
        include_live_julian=True,
        mutate_phone=True,
        generic_cause=True,
    )
    rep = validator.validate(snapshot=snap_ep2, draft=bad_ep2)
    codes = {v.code for v in rep.violations}
    assert rep.passed is False
    assert "UNEXPLAINED_PROP_REINTRODUCTION" in codes
    assert "SAME_BEAT_CLUE_SETUP_AND_PAYOFF" in codes
    assert "DEAD_CHARACTER_APPEARANCE" in codes
    assert "DESTROYED_PROP_MUTATION" in codes
    assert "GENERIC_CAUSAL_PLACEHOLDER" in codes

    # Flashback beat mutating destroyed prop does NOT fail DESTROYED_PROP_MUTATION
    # and does NOT overwrite present-day prop state when committed
    flashback_ep2 = _ep2_draft(
        redeclare_phone=False,
        same_beat_clue=False,
        include_live_julian=True,
        mutate_phone=True,
        flashback_phone_mutation=True,
        generic_cause=False,
    )
    rep_fb = validator.validate(snapshot=snap_ep2, draft=flashback_ep2)
    assert rep_fb.passed is True, rep_fb.violations
    repo.commit_episode_mutations(
        workspace_id=ws_id,
        series_id=sid,
        draft=flashback_ep2,
        production_package_sha256="4" * 64,
    )
    snap_ep3 = repo.load_snapshot(workspace_id=ws_id, series_id=sid, up_to_episode=2)
    assert snap_ep3.active_props["rotary_telephone"].state == "smashed and destroyed"


def test_legacy_v1_series_without_visual_bible_remains_compatible() -> None:
    repo = InMemoryStoryBibleRepository()
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    sid = repo.create_series_from_arc(
        workspace_id=ws_id,
        channel_id=ch_id,
        arc=_multi_episode_arc(with_bible=False),
    )
    snap = repo.load_snapshot(workspace_id=ws_id, series_id=sid, up_to_episode=0)
    legacy_draft = EpisodeScriptDraft(
        episode_number=1,
        title="Ep 1: Legacy",
        hook_line="The disconnected basement phone rang once at two fourteen AM.",
        beats=(
            ScriptBeat(
                scene_index=0,
                narration_text=" ".join(["cellar"] * 35),
                visual_prompt="Dark basement room with rotary telephone.",
                characters_present=("Maya",),
            ),
            ScriptBeat(
                scene_index=1,
                narration_text=" ".join(["footsteps"] * 35),
                visual_prompt="Flashlight beam across wet concrete floor.",
                characters_present=("Maya",),
            ),
            ScriptBeat(
                scene_index=2,
                narration_text=" ".join(["deadbolt"] * 35),
                visual_prompt="Iron cellar latch turning slowly.",
                characters_present=("Maya",),
            ),
        ),
        publish_title="Legacy V1 Episode",
    )
    rep = DeterministicContinuityValidator().validate(snapshot=snap, draft=legacy_draft)
    assert rep.passed is True
    pkg = compile_production_package(snapshot=snap, draft=legacy_draft)
    assert isinstance(pkg, ProductionPackageV1)
