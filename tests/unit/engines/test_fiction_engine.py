"""Unit tests for Phase 3 FictionEngine orchestration, revision caps, and Story Bible progression."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from media_platform.adapters.llm import DeterministicMockLLMProvider, StructuredLLMService
from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.core.errors import ValidationGateError
from media_platform.db.models.fiction import EpistemicState
from media_platform.engines.fiction import (
    FictionEngine,
    InMemoryStoryBibleRepository,
    NarrativeContinuityCritic,
)
from media_platform.ports.llm import ModelProfileRegistry


def _load_registry() -> ModelProfileRegistry:
    repo_root = Path(__file__).resolve().parents[3]
    return ModelProfileRegistry.from_yaml(repo_root / "config" / "model_profiles.yaml")


def _sample_arc_json() -> str:
    episodes = [
        {
            "episode_number": i,
            "title": f"Signal {i}: The Basement Line",
            "synopsis": (
                f"Episode {i} escalates Maya's search for the source of the dead-line calls."
            ),
            "hook_premise": f"At 2:14 AM in episode {i}, the unplugged landline rings once.",
            "cliffhanger_hook": f"A new waveform clue points behind locked door {i}.",
            "featured_characters": ["Maya", "Julian"],
            "facts_to_reveal": ["basement_key_copied"] if i == 1 else [],
        }
        for i in range(1, 4)
    ]
    return json.dumps(
        {
            "series_slug": "the-13th-voicemail",
            "series_title": "The 13th Voicemail",
            "premise": (
                "An audio forensics tech receives voicemails recorded inside rooms she locked."
            ),
            "tone_guide": "Claustrophobic analog noir, grounded sensory details, zero cliches.",
            "characters": [
                {
                    "name": "Maya",
                    "role": "PROTAGONIST",
                    "voice_id": "kokoro_af_heart",
                    "visual_signature": "Woman in charcoal rain coat, silver studio headphones",
                    "traits": {"occupation": "audio forensic analyst"},
                    "is_alive": True,
                    "introduced_episode_num": 1,
                },
                {
                    "name": "Julian",
                    "role": "ANTAGONIST",
                    "voice_id": "kokoro_am_michael",
                    "visual_signature": "Tall man in slate wool trench coat, brass key ring",
                    "traits": {"relation": "building landlord"},
                    "is_alive": True,
                    "introduced_episode_num": 1,
                },
            ],
            "initial_facts": [
                {
                    "fact_key": "basement_key_copied",
                    "summary": "Julian secretly forged a duplicate brass key to Maya's basement.",
                    "category": "SECRET",
                    "is_secret": True,
                    "introduced_episode_num": 1,
                }
            ],
            "initial_knowledge": [
                {
                    "character_name": "Julian",
                    "fact_key": "basement_key_copied",
                    "epistemic_state": "KNOWS",
                    "learned_in_episode_num": 0,
                    "source_note": "Julian cut the key before Episode 1.",
                }
            ],
            "episodes": episodes,
        }
    )


def _make_ep1_draft(*, leaky: bool, kill_julian: bool = False) -> str:
    mutations = []
    if not leaky:
        mutations.append(
            {
                "character_name": "Maya",
                "fact_key": "basement_key_copied",
                "new_state": "SUSPECTS",
                "revealed_in_scene_index": 1,
                "source_note": "Maya spots fresh brass shavings and hardware receipt.",
            }
        )
    return json.dumps(
        {
            "episode_number": 1,
            "title": "Signal 1: The Basement Line",
            "hook_line": "My brother's dead phone left a voicemail from inside my locked hallway.",
            "beats": [
                {
                    "scene_index": 0,
                    "speaker": "NARRATOR",
                    "narration_text": (
                        "At two fourteen in the morning, the disconnected landline on my desk "
                        "flashed red with a fresh voicemail recorded inside my locked hallway "
                        "while sleet rattled the panes."
                    ),
                    "visual_prompt": "Dark apartment hallway with blinking red voicemail light.",
                    "camera_motion": "zoom_in",
                    "transition_in": "cut",
                    "target_duration_sec": 10.0,
                    "characters_present": ["Maya"],
                    "facts_referenced_by_characters": {},
                    "is_flashback": False,
                },
                {
                    "scene_index": 1,
                    "speaker": "Maya",
                    "narration_text": (
                        "Sweeping my inspection beam across the steel bolt, fresh brass shavings "
                        "glittered on the concrete beside a receipt from Julian's hardware store. "
                        "Someone had copied my basement key without touching the keypad alarm."
                    ),
                    "visual_prompt": "Flashlight revealing brass key filings under basement latch.",
                    "camera_motion": "pan_left",
                    "transition_in": "fade",
                    "target_duration_sec": 14.0,
                    "characters_present": ["Maya"],
                    "facts_referenced_by_characters": {"Maya": ["basement_key_copied"]},
                    "is_flashback": False,
                },
                {
                    "scene_index": 2,
                    "speaker": "NARRATOR",
                    "narration_text": (
                        "In the background hiss of the tape, the cast-iron radiator ticked twice, "
                        "matching the pipe directly beneath my boots. Then the cellar handle "
                        "turned from the other side while the call timer kept counting upward."
                    ),
                    "visual_prompt": "Iron basement door handle rotating slowly in low light.",
                    "camera_motion": "zoom_in",
                    "transition_in": "dissolve",
                    "target_duration_sec": 15.0,
                    "characters_present": ["Maya", "Julian"],
                    "facts_referenced_by_characters": {"Julian": ["basement_key_copied"]},
                    "is_flashback": False,
                },
            ],
            "new_facts": [],
            "epistemic_mutations": mutations,
            "character_deaths": ["Julian"] if kill_julian else [],
            "timeline_events": [
                {
                    "episode_number": 1,
                    "sequence_order": 0,
                    "in_world_timestamp": "Night 1 - 02:14 AM",
                    "location": "Basement Hallway",
                    "description": "Maya finds brass filings while the live call plays.",
                    "involved_characters": ["Maya"],
                }
            ],
            "voice_id": "kokoro_af_heart",
            "bgm_mood": "dark_tension",
            "publish_title": "The Voicemail From Inside My Locked Hallway (Ep 1)",
            "publish_description": "Episode 1 of The 13th Voicemail.",
            "publish_tags": ["thriller", "shorts"],
        }
    )


def _make_ep2_draft(*, julian_flashback: bool) -> str:
    return json.dumps(
        {
            "episode_number": 2,
            "title": "Signal 2: The Duplicate Brass",
            "hook_line": "The dead landlord's key ring still opened my cellar door at dawn.",
            "beats": [
                {
                    "scene_index": 0,
                    "speaker": "NARRATOR",
                    "narration_text": (
                        "Before sunrise I bagged the brass shavings and replayed the earlier "
                        "security clip showing Julian testing locks along the basement corridor "
                        "three nights prior."
                    ),
                    "visual_prompt": "Grainy monochrome CCTV monitor showing corridor door.",
                    "camera_motion": "zoom_in",
                    "transition_in": "cut",
                    "target_duration_sec": 11.0,
                    "characters_present": ["Maya", "Julian"],
                    "facts_referenced_by_characters": {"Maya": ["basement_key_copied"]},
                    "is_flashback": julian_flashback,
                },
                {
                    "scene_index": 1,
                    "speaker": "Maya",
                    "narration_text": (
                        "I matched the brass alloy ridges under my bench loupe and saw a second "
                        "pair of boot prints pressed into the damp coal dust leading straight "
                        "toward the boiler crawlspace behind the utility meter."
                    ),
                    "visual_prompt": "Boot prints in damp dust pointing toward crawlspace hatch.",
                    "camera_motion": "pan_right",
                    "transition_in": "fade",
                    "target_duration_sec": 14.0,
                    "characters_present": ["Maya"],
                    "facts_referenced_by_characters": {},
                    "is_flashback": False,
                },
                {
                    "scene_index": 2,
                    "speaker": "NARRATOR",
                    "narration_text": (
                        "Inside the hatch sat a spare rotary phone wired directly into my wall "
                        "jack, its handset still warm against my palm when a second dial tone "
                        "chirped from the shadows behind me."
                    ),
                    "visual_prompt": "Close-up of spliced telephone wire inside dark crawlspace.",
                    "camera_motion": "zoom_in",
                    "transition_in": "dissolve",
                    "target_duration_sec": 14.0,
                    "characters_present": ["Maya"],
                    "facts_referenced_by_characters": {},
                    "is_flashback": False,
                },
            ],
            "new_facts": [],
            "epistemic_mutations": [],
            "character_deaths": [],
            "timeline_events": [],
            "voice_id": "kokoro_af_heart",
            "bgm_mood": "dark_tension",
            "publish_title": "The Second Phone Behind My Wall (Ep 2)",
            "publish_description": "Episode 2.",
            "publish_tags": ["thriller", "shorts"],
        }
    )


def test_fiction_engine_ep0_baseline_leak_repair_and_ep2_progression() -> None:
    mock = DeterministicMockLLMProvider(
        provider_name="mock",
        responses=[
            _sample_arc_json(),
            _make_ep1_draft(leaky=True, kill_julian=True),
            _make_ep1_draft(leaky=False, kill_julian=True),
            _make_ep2_draft(julian_flashback=False),
            _make_ep2_draft(julian_flashback=True),
        ],
    )
    svc = StructuredLLMService(
        providers={"mock": mock},
        registry=_load_registry(),
        budget_enforcer=InMemoryBudgetPolicyEnforcer(allow_paid_inference=False),
    )
    repo = InMemoryStoryBibleRepository()
    engine = FictionEngine(llm=svc, repository=repo, max_revisions=2)

    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    series_id, arc, cost = engine.plan_season_arc(
        workspace_id=ws_id,
        channel_id=ch_id,
        production_run_id=None,
        profile_name="mock_dev",
        concept_seed="Voicemails from locked hallway",
        num_episodes=3,
        use_cache=False,
    )
    assert len(arc.episodes) == 3
    assert cost == Decimal("0.000000")

    # Entering Ep 1: Julian already KNOWS via episode-0 baseline, Maya is UNAWARE
    pre_ep1 = repo.load_snapshot(workspace_id=ws_id, series_id=series_id, up_to_episode=0)
    assert pre_ep1.get_character_knowledge("Julian", "basement_key_copied") == EpistemicState.KNOWS
    assert pre_ep1.get_character_knowledge("Maya", "basement_key_copied") == EpistemicState.UNAWARE

    # Ep 1: Attempt 1 leaks basement_key_copied to Maya -> Attempt 2 repairs -> commits Julian death
    ep1 = engine.generate_episode_package(
        workspace_id=ws_id,
        series_id=series_id,
        episode_number=1,
        production_run_id=None,
        profile_name="mock_dev",
        use_cache=False,
    )
    assert ep1.revisions_used == 1
    assert ep1.production_package.audio_mix.subtitle_margin_v >= 420
    assert ep1.production_package.publish_metadata.contains_synthetic_media is True
    assert "Consistency cues: Maya" in ep1.production_package.scenes[0].visual_prompt

    # Ep 2: Maya now SUSPECTS basement_key_copied; live Julian blocked on attempt 1 -> flashback ok
    ep2 = engine.generate_episode_package(
        workspace_id=ws_id,
        series_id=series_id,
        episode_number=2,
        production_run_id=None,
        profile_name="mock_dev",
        use_cache=False,
    )
    assert ep2.revisions_used == 1
    assert "DEAD_CHARACTER_APPEARANCE" in mock.recorded_requests[-1].user_prompt


def test_fiction_engine_revision_cap_leaves_story_bible_unmutated() -> None:
    mock = DeterministicMockLLMProvider(
        provider_name="mock",
        responses=[
            _sample_arc_json(),
            _make_ep1_draft(leaky=True, kill_julian=True),
            _make_ep1_draft(leaky=True, kill_julian=True),
            _make_ep1_draft(leaky=True, kill_julian=True),
        ],
    )
    svc = StructuredLLMService(
        providers={"mock": mock},
        registry=_load_registry(),
        budget_enforcer=InMemoryBudgetPolicyEnforcer(allow_paid_inference=False),
    )
    repo = InMemoryStoryBibleRepository()
    engine = FictionEngine(llm=svc, repository=repo, max_revisions=2)

    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    series_id, _, _ = engine.plan_season_arc(
        workspace_id=ws_id,
        channel_id=ch_id,
        production_run_id=None,
        profile_name="mock_dev",
        concept_seed="Voicemails",
        num_episodes=3,
        use_cache=False,
    )

    with pytest.raises(ValidationGateError, match="EPISTEMIC_LEAK"):
        engine.generate_episode_package(
            workspace_id=ws_id,
            series_id=series_id,
            episode_number=1,
            production_run_id=None,
            profile_name="mock_dev",
            use_cache=False,
        )

    # Exactly 1 arc call + 3 script attempts (1 initial + 2 revisions)
    assert len(mock.recorded_requests) == 4
    # Story Bible must remain unmutated (Julian still alive, no timeline events committed)
    snap = repo.load_snapshot(workspace_id=ws_id, series_id=series_id, up_to_episode=1)
    assert snap.characters["Julian"].is_alive is True
    assert snap.timeline_events == ()


def test_stage2_llm_critic_runs_only_after_stage1_passes() -> None:
    critic_pass_json = json.dumps({"passed": True, "issues": []})
    mock = DeterministicMockLLMProvider(
        provider_name="mock",
        responses=[
            _sample_arc_json(),
            _make_ep1_draft(leaky=True),  # Stage 1 fails -> critic MUST NOT be called
            _make_ep1_draft(leaky=False),  # Stage 1 passes -> critic called next
            critic_pass_json,
        ],
    )
    svc = StructuredLLMService(
        providers={"mock": mock},
        registry=_load_registry(),
        budget_enforcer=InMemoryBudgetPolicyEnforcer(allow_paid_inference=False),
    )
    repo = InMemoryStoryBibleRepository()
    critic = NarrativeContinuityCritic(llm=svc, profile_name="mock_dev")
    engine = FictionEngine(llm=svc, repository=repo, critic=critic, max_revisions=2)

    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    series_id, _, _ = engine.plan_season_arc(
        workspace_id=ws_id,
        channel_id=ch_id,
        production_run_id=None,
        profile_name="mock_dev",
        concept_seed="Voicemails",
        num_episodes=3,
        use_cache=False,
    )
    res = engine.generate_episode_package(
        workspace_id=ws_id,
        series_id=series_id,
        episode_number=1,
        production_run_id=None,
        profile_name="mock_dev",
        enable_llm_critic=True,
        use_cache=False,
    )
    assert res.continuity_report.llm_critic_used is True
    assert res.revisions_used == 1
    assert len(mock.recorded_requests) == 4
