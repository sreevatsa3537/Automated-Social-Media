"""Zero-DB, zero-cost Phase 3 Fiction Engine end-to-end demonstration CLI.

Proves:
1. 10-episode psychological thriller arc planning under BudgetPolicyEnforcer (paid=False).
2. Pre-series baseline knowledge (episode 0) preserved entering Episode 1.
3. Deterministic epistemic leak detection on Attempt 1 (unaware character cites hidden secret).
4. Automatic targeted revision on Attempt 2 -> clean validation -> ProductionPackageV1 emission.
5. Relational Story Bible mutation commit ready for Episode 2.

Usage:
    uv run --active python scripts/demo_fiction_episode.py
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from pathlib import Path

from media_platform.adapters.llm import DeterministicMockLLMProvider, StructuredLLMService
from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.engines.fiction import FictionEngine, InMemoryStoryBibleRepository
from media_platform.ports.llm import ModelProfileRegistry


def _sample_arc_json() -> str:
    episodes = [
        {
            "episode_number": i,
            "title": f"Voicemail {i}: The Basement Tape",
            "synopsis": (
                f"Episode {i} deepens Maya's investigation into the midnight voicemail "
                "sent from her brother's disconnected line."
            ),
            "hook_premise": f"At 2:14 AM in episode {i}, Maya's dead landline rings once.",
            "cliffhanger_hook": f"The waveform timestamp matches the lock code on door {i}.",
            "featured_characters": ["Maya", "Julian"],
            "facts_to_reveal": ["basement_key_copied"] if i == 1 else [],
        }
        for i in range(1, 11)
    ]
    return json.dumps(
        {
            "series_slug": "the-13th-voicemail",
            "series_title": "The 13th Voicemail",
            "premise": (
                "An audio forensics tech receives time-stamped voicemails from her missing "
                "brother's apartment, recorded from inside rooms she locked herself."
            ),
            "tone_guide": "Claustrophobic analog noir, grounded sensory details, zero melodrama.",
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
                    "source_note": "Julian cut the duplicate key before Episode 1.",
                }
            ],
            "episodes": episodes,
        }
    )


def _leaky_episode_1_json() -> str:
    """Attempt 1 intentionally leaks `basement_key_copied` to unaware Maya in Beat 1."""
    return json.dumps(
        {
            "episode_number": 1,
            "title": "Voicemail 1: The Basement Tape",
            "hook_line": "My brother's dead phone left a voicemail from inside my locked hallway.",
            "beats": [
                {
                    "scene_index": 0,
                    "speaker": "NARRATOR",
                    "narration_text": (
                        "My brother's dead phone left a voicemail from inside my locked hallway "
                        "at exactly two fourteen in the morning while rain hammered the glass."
                    ),
                    "visual_prompt": "Dim apartment hallway with blinking red voicemail light.",
                    "camera_motion": "zoom_in",
                    "transition_in": "cut",
                    "target_duration_sec": 8.0,
                    "characters_present": ["Maya"],
                    "facts_referenced_by_characters": {},
                    "is_flashback": False,
                },
                {
                    "scene_index": 1,
                    "speaker": "Maya",
                    "narration_text": (
                        "I zoomed into the spectrogram and immediately told myself Julian had "
                        "forged a duplicate brass key to my basement door last Tuesday night "
                        "without leaving a single scratch on the deadbolt cylinder."
                    ),
                    "visual_prompt": "Close-up of audio waveform glowing green on dark monitor.",
                    "camera_motion": "pan_left",
                    "transition_in": "fade",
                    "target_duration_sec": 12.0,
                    "characters_present": ["Maya"],
                    "facts_referenced_by_characters": {"Maya": ["basement_key_copied"]},
                    "is_flashback": False,
                },
                {
                    "scene_index": 2,
                    "speaker": "NARRATOR",
                    "narration_text": (
                        "In the background hiss of the tape, the radiator clicked twice, the exact "
                        "rhythm of my own basement pipe three feet beneath my boots. Then the "
                        "door latch turned from the outside, and the recording did not stop. "
                        "The call timer was still counting up in real time."
                    ),
                    "visual_prompt": "Slow push toward iron basement door handle rotating slightly.",
                    "camera_motion": "zoom_in",
                    "transition_in": "dissolve",
                    "target_duration_sec": 15.0,
                    "characters_present": ["Maya", "Julian"],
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
            "publish_title": "The Voicemail From Inside My Locked Hallway (Ep 1)",
            "publish_description": "Episode 1 of The 13th Voicemail.",
            "publish_tags": ["thriller", "shorts", "mystery"],
        }
    )


def _repaired_episode_1_json() -> str:
    """Attempt 2 adds an EpistemicMutation at Beat 1 showing Maya discovering brass filings."""
    payload = json.loads(_leaky_episode_1_json())
    payload["beats"][1]["narration_text"] = (
        "When I swept a flashlight under the deadbolt, fresh brass shavings glittered on the "
        "concrete beside a receipt from Julian's hardware store. Someone had cut a copy of my "
        "basement key without ever touching the alarm panel."
    )
    payload["epistemic_mutations"] = [
        {
            "character_name": "Maya",
            "fact_key": "basement_key_copied",
            "new_state": "SUSPECTS",
            "revealed_in_scene_index": 1,
            "source_note": "Maya finds fresh brass key filings and Julian's hardware receipt.",
        }
    ]
    payload["timeline_events"] = [
        {
            "episode_number": 1,
            "sequence_order": 0,
            "in_world_timestamp": "Night 1 - 02:14 AM",
            "location": "Maya's Basement Hallway",
            "description": "Maya receives live voicemail and finds brass key shavings.",
            "involved_characters": ["Maya"],
        }
    ]
    return json.dumps(payload)


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    registry = ModelProfileRegistry.from_yaml(repo_root / "config" / "model_profiles.yaml")
    enforcer = InMemoryBudgetPolicyEnforcer(
        allow_paid_inference=False,
        daily_budget_usd=Decimal("0.00"),
        per_job_max_cost_usd=Decimal("0.00"),
    )
    mock = DeterministicMockLLMProvider(
        provider_name="mock",
        responses=[
            _sample_arc_json(),
            _leaky_episode_1_json(),
            _repaired_episode_1_json(),
        ],
    )
    llm_svc = StructuredLLMService(
        providers={"mock": mock},
        registry=registry,
        budget_enforcer=enforcer,
    )
    story_repo = InMemoryStoryBibleRepository()
    engine = FictionEngine(llm=llm_svc, repository=story_repo)

    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()

    series_id, arc, arc_cost = engine.plan_season_arc(
        workspace_id=ws_id,
        channel_id=ch_id,
        production_run_id=None,
        profile_name="mock_dev",
        concept_seed="Voicemails from inside a locked apartment",
        num_episodes=10,
        use_cache=False,
    )
    result = engine.generate_episode_package(
        workspace_id=ws_id,
        series_id=series_id,
        episode_number=1,
        production_run_id=None,
        profile_name="mock_dev",
        use_cache=False,
    )
    updated_snapshot = story_repo.load_snapshot(
        workspace_id=ws_id, series_id=series_id, up_to_episode=1
    )

    print("\n=== Phase 3 Fiction Engine Demo (Zero-DB, $0.00 Spend) ===\n")
    print(f"Series Planned : {arc.series_title} ({len(arc.episodes)} episodes, cost=${arc_cost})")
    print(f"Episode Output : Ep {result.episode_number} - {result.draft.title}")
    print(f"Revisions Used : {result.revisions_used} (Attempt 1 epistemic leak caught & repaired!)")
    print(f"Word Count     : {result.continuity_report.word_count} words")
    print(f"Est. Runtime   : {result.continuity_report.estimated_duration_sec}s")
    print(f"Package SHA256 : {result.production_package_sha256}")
    print(f"Maya Knowledge : {updated_snapshot.get_character_knowledge('Maya', 'basement_key_copied')}")
    print(f"Total Cost USD : ${result.total_cost_usd}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
