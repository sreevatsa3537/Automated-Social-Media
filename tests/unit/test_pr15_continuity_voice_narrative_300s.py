"""Unit tests for PR #15: narrator locking, causal narrative, visual continuity, and <=300s cap."""

from __future__ import annotations

import array
import io
import json
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
    VoiceStudioTTSAdapter,
    probe_sd_cli_capabilities,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts import (
    AudioMixDirective,
    NarratorVoiceConfig,
    ProductionPackageV1,
    ProductionPackageV2,
    PropStateSnapshot,
    PublishMetadata,
    SceneContinuityMetadata,
    SceneDirective,
    SceneDirectiveV2,
    VisualContinuitySpec,
    parse_production_package,
)
from media_platform.core.constants import MAX_FILM_DURATION_SEC
from media_platform.core.errors import ValidationGateError
from media_platform.db.models.fiction import CharacterRole, EpistemicState, FactCategory
from media_platform.engines.fiction import (
    CharacterKnowledgeEntry,
    CharacterProfile,
    DeterministicContinuityValidator,
    EpisodeOutline,
    EpisodeScriptDraft,
    InMemoryStoryBibleRepository,
    PropRecord,
    PropStateChange,
    ScriptBeat,
    SeasonArcPlan,
    StoryBibleSnapshot,
    StoryFactSpec,
    ValidatorConfig,
    compile_production_package,
)
from media_platform.ports.media import (
    SceneSemanticAudit,
    SceneVisualPromptSpec,
    SceneVisualResult,
    build_scene_visual_prompt,
    encode_scene_continuity_context,
)
from media_platform.production import (
    FILM_DURATION_POLICY,
    MediaProductionPipeline,
    ProductionDurationPolicy,
    ScenePlanner,
    TechnicalQAGate,
    resolve_scene_timings,
    run_visual_semantic_audit,
    split_continuous_narration_to_scenes,
)


def _make_wav_bytes(*, sample_rate_hz: int = 48_000, frames: int = 48_000) -> bytes:
    buf = io.BytesIO()
    samples = array.array("h", [1200] * frames)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def _basement_visual_bible() -> VisualContinuitySpec:
    return VisualContinuitySpec(
        primary_location_id="cellar_storage_room",
        primary_location_description="Windowless concrete basement storage room with iron door",
        environment_type="interior",
        time_of_day="night",
        lighting_source="single handheld cold LED flashlight and dim red breaker LED",
        lighting_direction="low angled side beam cutting across concrete",
        lighting_intensity_and_temp="low-key 5600K narrow beam in near darkness",
        lighting_palette="deep charcoal shadows, cold slate blue, dim crimson LED",
        color_grade="desaturated 35mm analog noir film still",
        cinematic_style_anchor="enclosed concrete basement thriller cinematography",
        character_visual_signatures={
            "Maya": "Woman in charcoal raincoat carrying silver handheld recorder"
        },
        recurring_environment_details=("damp poured concrete walls", "overhead copper water pipe"),
        recurring_prop_descriptions={
            "breaker_key": "scratched brass padlock key on red tag",
            "cassette_deck": "weathered black portable cassette recorder",
        },
        forbidden_visual_elements=("sunny meadow", "exterior porch"),
        series_visual_seed=774100,
    )


def _make_causal_snapshot() -> StoryBibleSnapshot:
    return StoryBibleSnapshot(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        series_id=uuid.uuid4(),
        series_slug="cellar-frequency",
        series_title="Cellar Frequency",
        premise=(
            "An acoustic tech trapped in her basement decodes a live tape proving who locked her in."
        ),
        tone_guide="Grounded enclosed psychological thriller.",
        total_planned_episodes=5,
        as_of_episode=0,
        characters={
            "Maya": CharacterProfile(
                name="Maya",
                role=CharacterRole.PROTAGONIST,
                visual_signature="Woman in charcoal raincoat carrying silver handheld recorder",
            ),
            "Julian": CharacterProfile(
                name="Julian",
                role=CharacterRole.ANTAGONIST,
                visual_signature="Tall landlord in wool trench coat",
            ),
        },
        facts={
            "locked_from_inside": StoryFactSpec(
                fact_key="locked_from_inside",
                summary="The padlock was shut using a duplicate brass key cut earlier that night.",
                category=FactCategory.SECRET,
                is_secret=True,
                introduced_episode_num=1,
            ),
        },
        knowledge_history=(
            CharacterKnowledgeEntry(
                character_name="Julian",
                fact_key="locked_from_inside",
                epistemic_state=EpistemicState.KNOWS,
                learned_in_episode_num=0,
            ),
        ),
        outlines={
            1: EpisodeOutline(
                episode_number=1,
                title="Ep 1: Locked Cellar",
                synopsis="Maya traces a recording inside her locked basement.",
                hook_premise="The cassette deck plays her own breathing from five minutes ago.",
                cliffhanger_hook="The red key tag slides back beneath the iron door.",
                featured_characters=("Maya",),
                target_duration_sec=60,
            )
        },
        timeline_events=(),
        narrator_tts_provider="voicestudio",
        narrator_tts_model="omnivoice-gguf",
        narrator_voice_profile_id="prof_maya_narrator_01",
        voice_seed=4242,
        voice_instructions="calm low-pitched narration",
        visual_continuity=_basement_visual_bible(),
        max_film_duration_sec=300,
    )


def _valid_causal_draft() -> EpisodeScriptDraft:
    return EpisodeScriptDraft(
        episode_number=1,
        title="Ep 1: Locked Cellar",
        hook_line="The basement cassette deck played my own breathing from five minutes ago.",
        protagonist_goal="Escape the locked basement before the intruder returns.",
        personal_stakes="If Maya cannot open the iron door before sunrise, her inhaler runs out.",
        target_duration_sec=60,
        initial_props=(
            PropRecord(
                prop_id="breaker_key",
                description="scratched brass padlock key on red tag",
                location_id="cellar_storage_room",
                state="hanging on hook",
                holder=None,
                introduced_scene_index=0,
            ),
            PropRecord(
                prop_id="cassette_deck",
                description="weathered black portable cassette recorder",
                location_id="cellar_storage_room",
                state="stopped on workbench",
                holder="Maya",
                introduced_scene_index=0,
            ),
        ),
        beats=(
            ScriptBeat(
                scene_index=0,
                narration_text=(
                    "At two fourteen AM, the basement cassette deck clicked on by itself "
                    "and played my own breathing from five minutes earlier while the heavy "
                    "iron cellar door stood bolted shut behind me."
                ),
                visual_prompt=(
                    "Close-up of weathered black portable cassette recorder spinning on a "
                    "concrete basement workbench with red LED glowing"
                ),
                characters_present=("Maya",),
                narrative_function="hook_anomaly",
                protagonist_objective="Find out who started the recorder inside the locked room",
                action="Maya shines her flashlight over the spinning cassette deck",
                information_revealed="Someone recorded her inside the basement minutes ago",
                obstacle_or_conflict="The iron cellar door is bolted from the outside",
                cause_from_previous_beat="",
                consequence="Maya checks the workbench hook for the spare brass key",
                location_id="cellar_storage_room",
                environment_type="interior",
                time_of_day="night",
                prop_changes=(
                    PropStateChange(
                        prop_id="cassette_deck",
                        new_state="playing tape",
                        reason="Timer switch triggered automatically at 2:14 AM",
                    ),
                ),
                clue_setup_keys=("tape_hum_60hz", "breaker_key"),
            ),
            ScriptBeat(
                scene_index=1,
                narration_text=(
                    "I reached for the spare brass key on the wall hook to unlock the iron "
                    "exit before my inhaler failed, only to see fresh metal shavings dusted "
                    "over the concrete floor beside the empty peg."
                ),
                visual_prompt=(
                    "Narrow flashlight beam illuminating empty iron wall hook and bright "
                    "brass metal shavings on damp concrete cellar floor"
                ),
                characters_present=("Maya",),
                narrative_function="discovery",
                protagonist_objective="Recover the missing spare key and unlock the cellar",
                action="Maya inspects the empty hook and collects the brass shavings",
                information_revealed="The spare brass key was filed and copied right here",
                obstacle_or_conflict="She has no key to force the steel deadbolt",
                cause_from_previous_beat="Hearing the live tape forced Maya to grab the exit key",
                consequence="She rewinds the tape to isolate the sound of the lock turning",
                location_id="cellar_storage_room",
                environment_type="interior",
                time_of_day="night",
                prop_changes=(
                    PropStateChange(
                        prop_id="breaker_key",
                        new_state="missing from hook",
                        reason="Intruder removed the brass key from the basement wall hook",
                    ),
                ),
                clue_setup_keys=("brass_shavings",),
            ),
            ScriptBeat(
                scene_index=2,
                narration_text=(
                    "Rewinding the cassette exposed the sixty-hertz hum of the breaker box "
                    "right beside my boots, meaning the person who filed that brass key "
                    "never left the basement at all as the padlock clicked open from inside."
                ),
                visual_prompt=(
                    "Low-angle shot of basement breaker box glowing dim red next to Maya's "
                    "boots as the iron cellar latch slowly turns in darkness"
                ),
                characters_present=("Maya",),
                narrative_function="reversal",
                protagonist_objective="Survive the confrontation inside the dark cellar",
                action="Maya switches off her flashlight after recognizing the breaker hum",
                information_revealed="The intruder is still inside the basement room with her",
                obstacle_or_conflict="Darkness conceals where the intruder stands",
                cause_from_previous_beat="Missing key and shavings drove Maya to rewind the tape",
                consequence="She realizes the opening hook tape was recorded from across the room",
                location_id="cellar_storage_room",
                environment_type="interior",
                time_of_day="night",
                clue_payoff_keys=("tape_hum_60hz", "brass_shavings"),
            ),
        ),
        voice_id="llm_tried_to_change_voice",
        publish_title="The Basement Tape Was Recorded Inside The Room",
        publish_tags=("thriller", "mystery"),
    )


# ---------------------------------------------------------------------------
# Stage 1: VoiceStudio capability probe, voice locking, and single-pass fallback
# ---------------------------------------------------------------------------


def test_voicestudio_probe_voice_validation_and_supported_parameter_gating(
    tmp_path: Path,
) -> None:
    wav_bytes = _make_wav_bytes(sample_rate_hz=48_000, frames=24_000)
    captured_bodies: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "version": "0.6.3",
                    "engine": "omnivoice-gguf",
                    "device": "vulkan",
                },
            )
        if req.url.path == "/openapi.json":
            return httpx.Response(
                200,
                json={
                    "paths": {
                        "/profiles": {"get": {}},
                        "/v1/audio/speech": {
                            "post": {
                                "requestBody": {
                                    "content": {
                                        "application/json": {
                                            "schema": {
                                                "properties": {
                                                    "model": {"type": "string"},
                                                    "input": {"type": "string"},
                                                    "voice": {"type": "string"},
                                                    "speed": {"type": "number"},
                                                    "seed": {"type": "integer"},
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
            )
        if req.url.path == "/profiles":
            return httpx.Response(
                200,
                json=[{"id": "prof_saved_01", "name": "Deep Narrator"}],
            )
        if req.url.path == "/v1/audio/speech":
            captured_bodies.append(json.loads(req.content.decode()))
            return httpx.Response(200, content=wav_bytes)
        return httpx.Response(404)

    adapter = VoiceStudioTTSAdapter(
        base_url="http://127.0.0.1:3900",
        model="omnivoice",
        seed=1337,
        instructions="whispering",  # NOT in mocked openapi schema -> must NOT be sent
        verify_profile_exists=True,
        transport=httpx.MockTransport(_handler),
    )
    caps = adapter.probe_capabilities()
    assert caps.reachable is True
    assert caps.active_engine == "omnivoice-gguf"
    assert caps.supports_seed is True
    assert caps.supports_instructions is False
    assert caps.supports_persistent_profiles is True
    assert caps.available_profile_ids == ("prof_saved_01",)

    # Rejects foreign Kokoro ID and reserved OpenAI alias (never silently picks first profile)
    with pytest.raises(ValidationGateError, match="Cross-provider"):
        adapter.synthesize(
            text="Hello world.", voice_id="kokoro_am_onyx", output_path=tmp_path / "a.wav"
        )
    with pytest.raises(ValidationGateError, match="reserved unconditioned alias"):
        adapter.synthesize(text="Hello world.", voice_id="onyx", output_path=tmp_path / "b.wav")
    with pytest.raises(ValidationGateError, match="was not found in saved profiles"):
        adapter.synthesize(
            text="Hello world.", voice_id="nonexistent_prof", output_path=tmp_path / "c.wav"
        )

    # Explicit valid profile succeeds; seed sent (supported), instructions omitted (unsupported)
    res = adapter.synthesize(
        text="The iron cellar door clicked shut.",
        voice_id="prof_saved_01",
        output_path=tmp_path / "ok.wav",
    )
    assert res.voice_profile_id == "prof_saved_01"
    assert captured_bodies[-1]["voice"] == "prof_saved_01"
    assert captured_bodies[-1]["seed"] == 1337
    assert "instructions" not in captured_bodies[-1]


def test_single_pass_continuous_narration_fallback_segments_cleanly(tmp_path: Path) -> None:
    tts = SyntheticTTSAdapter()
    aligner = ProportionalAlignmentAdapter()
    scene_texts = [
        "At two fourteen AM the basement tape clicked on.",
        "Fresh brass filings glittered beside the empty wall hook.",
        "The sixty hertz hum proved someone stayed inside.",
    ]
    full_text = " ".join(scene_texts)
    full_wav = tmp_path / "full.wav"
    tts_res = tts.synthesize(text=full_text, voice_id="locked_narrator", output_path=full_wav)
    align_res = aligner.align(
        audio_path=tts_res.audio_path,
        transcript_text=full_text,
        output_json_path=tmp_path / "full_align.json",
    )

    seg_paths, seg_durs, seg_words = split_continuous_narration_to_scenes(
        full_wav_path=tts_res.audio_path,
        full_words=align_res.words,
        scene_texts=scene_texts,
        output_dir=tmp_path / "segs",
    )
    assert len(seg_paths) == 3
    assert all(p.is_file() for p in seg_paths)
    assert all(d > 0.0 for d in seg_durs)
    assert [len(w) for w in seg_words] == [len(t.split()) for t in scene_texts]


def test_compile_package_enforces_series_narrator_and_preserves_v1_hash() -> None:
    snap = _make_causal_snapshot()
    draft = _valid_causal_draft()
    pkg = compile_production_package(snapshot=snap, draft=draft)
    assert isinstance(pkg, ProductionPackageV2)
    # LLM tried "llm_tried_to_change_voice", but series lock won:
    assert pkg.narrator.voice_profile_id == "prof_maya_narrator_01"
    assert pkg.audio_mix.voice_id == "prof_maya_narrator_01"
    assert pkg.max_film_duration_sec == 300

    # Round-trip parser handles both v1 and v2
    reloaded = parse_production_package(pkg.model_dump(mode="json"))
    assert isinstance(reloaded, ProductionPackageV2)
    assert reloaded.canonical_sha256() == pkg.canonical_sha256()

    # V1 canonical payload has zero unexpected v2 fields
    v1 = ProductionPackageV1(
        workspace_id=snap.workspace_id,
        channel_id=snap.channel_id,
        engine_type="FICTION",
        source_reference_id="legacy:ep-001",
        hook_text="Hook.",
        scenes=(SceneDirective(scene_index=0, narration_text="Line.", visual_prompt="Room."),),
        audio_mix=AudioMixDirective(voice_id="kokoro_af_heart"),
        publish_metadata=PublishMetadata(title="Legacy Ep 1"),
    )
    dumped_v1 = v1.model_dump(mode="json")
    assert set(dumped_v1.keys()) == {
        "schema_version",
        "workspace_id",
        "channel_id",
        "engine_type",
        "source_reference_id",
        "hook_text",
        "scenes",
        "audio_mix",
        "publish_metadata",
    }
    assert isinstance(parse_production_package(dumped_v1), ProductionPackageV1)


# ---------------------------------------------------------------------------
# Stage 2: Causal narrative, prop ledger & setting transition validation
# ---------------------------------------------------------------------------


def test_causal_narrative_validator_accepts_earned_arc_and_rejects_defects() -> None:
    snap = _make_causal_snapshot()
    validator = DeterministicContinuityValidator(
        ValidatorConfig.for_target_duration(60, max_duration_sec=300, strict_causal_validation=True)
    )
    good = _valid_causal_draft()
    rep_ok = validator.validate(snapshot=snap, draft=good)
    assert rep_ok.passed is True, rep_ok.violations

    # Missing objective & stakes
    no_goal = good.model_copy(
        update={
            "protagonist_goal": "",
            "personal_stakes": "",
            "beats": tuple(b.model_copy(update={"protagonist_objective": ""}) for b in good.beats),
        }
    )
    codes_goal = {v.code for v in validator.validate(snapshot=snap, draft=no_goal).violations}
    assert "MISSING_PROTAGONIST_OBJECTIVE" in codes_goal
    assert "MISSING_PERSONAL_STAKES" in codes_goal

    # Disconnected prop parade (no cause_from_previous_beat, no consequence)
    disconnected = good.model_copy(
        update={
            "beats": (
                good.beats[0],
                good.beats[1].model_copy(
                    update={
                        "cause_from_previous_beat": "",
                        "action": "",
                        "information_revealed": "",
                        "consequence": "",
                    }
                ),
                good.beats[2],
            )
        }
    )
    codes_disc = {v.code for v in validator.validate(snapshot=snap, draft=disconnected).violations}
    assert "DISCONNECTED_CAUSAL_BEAT" in codes_disc
    assert "BEAT_NO_CONSEQUENCE" in codes_disc

    # Unexplained basement -> exterior jump & daylight drift
    drift_draft = good.model_copy(
        update={
            "beats": (
                good.beats[0],
                good.beats[1].model_copy(
                    update={
                        "location_id": "front_lawn",
                        "environment_type": "exterior",
                        "time_of_day": "day",
                        "transition_reason": "",
                        "visual_prompt": "Bright daylight exterior of house front yard.",
                    }
                ),
                good.beats[2],
            )
        }
    )
    codes_drift = {v.code for v in validator.validate(snapshot=snap, draft=drift_draft).violations}
    assert "UNMOTIVATED_LOCATION_TRANSITION" in codes_drift

    # Interior prompt depicting house exterior rejected even when location_id unchanged
    ext_in_int = good.model_copy(
        update={
            "beats": (
                good.beats[0],
                good.beats[1].model_copy(
                    update={"visual_prompt": "Outside of house facade under bright daylight sun"}
                ),
                good.beats[2],
            )
        }
    )
    codes_vis = {v.code for v in validator.validate(snapshot=snap, draft=ext_in_int).violations}
    assert "VISUAL_LOCATION_DRIFT" in codes_vis
    assert "VISUAL_LIGHTING_DRIFT" in codes_vis

    # Explicit transition_reason allows an intentional location move
    explicit_move = good.model_copy(
        update={
            "beats": (
                good.beats[0],
                good.beats[1].model_copy(
                    update={
                        "location_id": "stairwell",
                        "transition_reason": "Maya climbs the cellar steps toward the exit door",
                    }
                ),
                good.beats[2].model_copy(update={"location_id": "stairwell"}),
            )
        }
    )
    assert validator.validate(snapshot=snap, draft=explicit_move).passed is True

    # Unsupported prop change (empty reason) & unearned twist
    bad_prop_twist = good.model_copy(
        update={
            "beats": (
                good.beats[0],
                good.beats[1].model_copy(
                    update={
                        "prop_changes": (
                            PropStateChange(prop_id="breaker_key", new_state="teleported", reason=""),
                        )
                    }
                ),
                good.beats[2].model_copy(update={"clue_payoff_keys": ()}),
            )
        }
    )
    codes_pt = {v.code for v in validator.validate(snapshot=snap, draft=bad_prop_twist).violations}
    assert "UNSUPPORTED_PROP_STATE_CHANGE" in codes_pt
    assert "UNEARNED_TWIST" in codes_pt


# ---------------------------------------------------------------------------
# Stage 3: Visual continuity prompt compiler, semantic audit & sd-cli probe
# ---------------------------------------------------------------------------


def test_visual_prompt_compiler_locks_night_interior_and_distinguishes_semantic_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bible = _basement_visual_bible()
    sc = SceneContinuityMetadata(
        location_id="cellar_storage_room",
        location_description=bible.primary_location_description,
        environment_type="interior",
        time_of_day="night",
        characters_present=("Maya",),
        prop_states=(
            PropStateSnapshot(
                prop_id="cassette_deck",
                description="weathered black portable cassette recorder",
                location_id="cellar_storage_room",
                state="playing tape",
                holder="Maya",
            ),
        ),
    )
    ctx = encode_scene_continuity_context(visual_continuity=bible, scene_continuity=sc)
    spec = build_scene_visual_prompt(
        scene_index=0,
        visual_prompt="Close-up of cassette recorder spinning on concrete workbench",
        narration_text="The tape clicked on in the dark basement.",
        scene_context=ctx,
    )
    # Setting & lighting appear BEFORE cinematography boilerplate; no raw hook repetition
    assert spec.cinematic_prompt.lower().startswith("nighttime, interior")
    assert "daylight" in spec.negative_prompt.lower()
    assert "outside of house" in spec.negative_prompt.lower()
    assert "abstract geometric rectangles" in spec.negative_prompt.lower()
    assert "sunny meadow" in spec.negative_prompt.lower()
    assert spec.series_visual_seed == 774100

    # Visual semantic audit marks UNVERIFIED when no real vision reviewer is supplied
    dummy_png = tmp_path / "f.png"
    dummy_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 256)
    vis = SceneVisualResult(
        scene_index=0,
        image_path=dummy_png,
        media_type="image",
        width=576,
        height=1024,
        sha256_hash="a" * 64,
        source_provider="open_gen_ai_sd_cpp",
        model_id="dreamshaper",
        params_hash="b" * 64,
        prompt_used=spec.cinematic_prompt,
    )
    unverified = run_visual_semantic_audit(visual_results=[vis], prompt_specs=[spec], reviewer=None)
    assert unverified.status == "UNVERIFIED"
    assert unverified.human_review_required is True

    class _FakeVisionReviewer:
        def review_scene_visual(
            self, *, visual: SceneVisualResult, spec: SceneVisualPromptSpec
        ) -> SceneSemanticAudit:
            return SceneSemanticAudit(
                scene_index=visual.scene_index,
                status="VERIFIED_PASS",
                score=0.92,
                location_match=True,
                environment_match=True,
                time_of_day_match=True,
                lighting_match=True,
                explanation="Dark concrete interior basement matches night lighting lock.",
            )

    verified = run_visual_semantic_audit(
        visual_results=[vis], prompt_specs=[spec], reviewer=_FakeVisionReviewer()
    )
    assert verified.status == "VERIFIED_PASS"

    # sd-cli capability probe inspects --help instead of inventing unsupported flags
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 0, stdout="Usage: sd-cli --init-img PATH --strength FLOAT --steps N", stderr=""
        ),
    )
    sd_caps = probe_sd_cli_capabilities("sd-cli")
    assert sd_caps.help_probed is True
    assert sd_caps.supports_init_img is True
    assert sd_caps.supports_strength is True
    assert sd_caps.supports_ip_adapter is False


# ---------------------------------------------------------------------------
# Stage 4 (in-memory parity) & Stage 5: Hard 300-second film duration cap
# ---------------------------------------------------------------------------


def test_in_memory_story_bible_persists_settings_and_hard_300s_duration_cap() -> None:
    repo = InMemoryStoryBibleRepository()
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    arc = SeasonArcPlan(
        series_slug="locked-vault",
        series_title="Locked Vault",
        premise="An archivist trapped in a midnight vault discovers the lock logs were faked.",
        tone_guide="Claustrophobic procedural thriller.",
        characters=(
            CharacterProfile(
                name="Maya",
                role=CharacterRole.PROTAGONIST,
                visual_signature="Charcoal coat and headlamp",
            ),
        ),
        initial_facts=(
            StoryFactSpec(
                fact_key="faked_log",
                summary="Access log timestamps were shifted back an hour.",
                category=FactCategory.SECRET,
            ),
        ),
        episodes=(
            EpisodeOutline(
                episode_number=1,
                title="Ep 1: The Log",
                synopsis="Maya inspects the midnight vault access sheet.",
                hook_premise="The vault door sealed with her name already signed out.",
                cliffhanger_hook="Another signature appears fresh in wet ink.",
                featured_characters=("Maya",),
                target_duration_sec=120,
            ),
        ),
        narrator_tts_provider="voicestudio",
        narrator_tts_model="omnivoice-gguf",
        narrator_voice_profile_id="prof_vault_01",
        voice_seed=99,
        voice_instructions="measured low tone",
        visual_continuity=_basement_visual_bible(),
        max_film_duration_sec=300,
    )
    sid = repo.create_series_from_arc(workspace_id=ws_id, channel_id=ch_id, arc=arc)
    loaded = repo.load_snapshot(workspace_id=ws_id, series_id=sid, up_to_episode=0)
    assert loaded.narrator_voice_profile_id == "prof_vault_01"
    assert loaded.max_film_duration_sec == 300
    assert loaded.visual_continuity == _basement_visual_bible()

    # Cannot configure ProductionDurationPolicy or destination overrides above 300s
    assert MAX_FILM_DURATION_SEC == 300
    with pytest.raises(ValidationError):
        ProductionDurationPolicy(max_total_duration_sec=300.1)
    with pytest.raises(ValidationError):
        ProductionDurationPolicy(destination_max_durations_sec={"film": 301.0})

    # 300.0s film accepted, 300.1s rejected at both post-TTS total limit and TechnicalQAGate
    planner = ScenePlanner(duration_policy=FILM_DURATION_POLICY)
    twelve_scenes_300s = ProductionPackageV2(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="film:300s",
        hook_text="Hook.",
        scenes=tuple(
            SceneDirectiveV2(
                scene_index=i,
                narration_text="A crisp tense sentence spoken steadily.",
                visual_prompt=f"Basement scene {i}",
                min_duration_sec=25.0,
            )
            for i in range(12)
        ),
        audio_mix=AudioMixDirective(voice_id="prof_vault_01"),
        narrator=NarratorVoiceConfig(
            tts_provider="voicestudio", voice_profile_id="prof_vault_01"
        ),
        visual_continuity=_basement_visual_bible(),
        target_duration_sec=300,
        max_film_duration_sec=300,
        publish_metadata=PublishMetadata(title="Five Minute Film"),
    )
    plan_300 = planner.plan(twelve_scenes_300s)
    slots, _, _, _ = resolve_scene_timings(
        plan_300, [24.75] * 12, duration_policy=FILM_DURATION_POLICY
    )
    assert sum(slots) == pytest.approx(300.0)

    # 300.1s rejected specifically on total film duration limit (each scene <= 25.1s < 30.0s cap)
    with pytest.raises(ValidationGateError, match=r"actual total duration.*exceeds limit"):
        resolve_scene_timings(
            plan_300, [24.75] * 11 + [24.85], duration_policy=FILM_DURATION_POLICY
        )

    # TechnicalQAGate independently rejects rendered files > 300.0s
    qa = TechnicalQAGate()
    over_probe = {
        "has_video": True,
        "has_audio": True,
        "width": 1080,
        "height": 1920,
        "fps": 30.0,
        "video_codec": "h264",
        "audio_codec": "aac",
        "audio_sample_rate_hz": 48000,
        "video_duration_sec": 300.1,
        "audio_duration_sec": 300.1,
    }
    qa_res = qa.evaluate_parsed(
        probe=over_probe, integrated_lufs=-14.0, black_total_sec=0.0, silence_max_sec=0.0
    )
    assert qa_res.passed is False
    assert any("exceeds maximum allowed duration" in f for f in qa_res.failures)


def test_pipeline_single_pass_tts_calls_synthesizer_once_for_all_scenes(tmp_path: Path) -> None:
    tts_calls: list[tuple[str, str]] = []

    class _CountingTTS(SyntheticTTSAdapter):
        def synthesize(self, *, text: str, voice_id: str, output_path: Path) -> Any:
            tts_calls.append((voice_id, text))
            return super().synthesize(text=text, voice_id=voice_id, output_path=output_path)

    class _StopAfterTTSVisuals(SyntheticVisualAdapter):
        def generate_scene_visual(self, **kwargs: Any) -> Any:
            raise RuntimeError("stop_after_tts_verified")

    store = LocalObjectStorageAdapter(root_dir=tmp_path / "store")
    store.ensure_bucket()
    pipe = MediaProductionPipeline(
        tts=_CountingTTS(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=_StopAfterTTSVisuals(),
        bgm=SyntheticBGMAdapter(),
        storage=store,
        allow_placeholder_visuals=True,
        continuous_narration_fallback=True,
    )
    snap = _make_causal_snapshot()
    pkg = compile_production_package(snapshot=snap, draft=_valid_causal_draft())
    with pytest.raises(RuntimeError, match="stop_after_tts_verified"):
        pipe.produce_package(
            package=pkg,
            production_run_id=uuid.uuid4(),
            work_dir=tmp_path / "work",
            prefer_qsv=False,
        )
    # Exactly ONE TTS request for all 3 scenes, using the locked series narrator profile
    assert len(tts_calls) == 1
    assert tts_calls[0][0] == "prof_maya_narrator_01"
