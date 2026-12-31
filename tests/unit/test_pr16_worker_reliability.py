"""Unit tests for PR #16 Commit 1: Worker reliability, narrator propagation & duration policy."""

from __future__ import annotations

import argparse
import array
import importlib.util
import io
import json
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from media_platform.adapters.llm import DeterministicMockLLMProvider, StructuredLLMService
from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticVisualAdapter,
    VoiceStudioTTSAdapter,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts import (
    AudioMixDirective,
    NarratorVoiceConfig,
    ProductionPackageV1,
    ProductionPackageV2,
    PublishMetadata,
    SceneDirective,
    SceneDirectiveV2,
)
from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.core.errors import ValidationGateError
from media_platform.core.visual_config import VisualProviderSettings
from media_platform.db.models.fiction import CharacterRole, FactCategory
from media_platform.engines.fiction import (
    CharacterProfile,
    DeterministicContinuityValidator,
    EpisodeOutline,
    EpisodeScriptDraft,
    FictionEngine,
    InMemoryStoryBibleRepository,
    ScriptBeat,
    StoryBibleSnapshot,
    StoryFactSpec,
    compile_production_package,
)
from media_platform.ports.llm import ModelProfileRegistry
from media_platform.ports.media import SceneVisualResult, build_scene_visual_prompt
from media_platform.production import (
    FILM_DURATION_POLICY,
    MediaProductionPipeline,
    TechnicalQAGate,
    evaluate_metadata_relevance,
    generate_visual_contact_sheet,
)
from media_platform.production.visual_validation import _FRAME_BYTES, _compute_frame_metrics
from media_platform.worker import MediaRenderWorker

WORKER_CLI_PATH = Path(__file__).resolve().parents[2] / "scripts" / "run_media_worker.py"


def _load_worker_cli_module() -> Any:
    spec = importlib.util.spec_from_file_location("run_media_worker_pr16", WORKER_CLI_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_wav_bytes(*, sample_rate_hz: int = 48_000, frames: int = 24_000) -> bytes:
    buf = io.BytesIO()
    samples = array.array("h", [1200] * frames)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def _make_snapshot(*, with_narrator: bool = True, max_dur: int = 300) -> StoryBibleSnapshot:
    return StoryBibleSnapshot(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        series_id=uuid.uuid4(),
        series_slug="pr16-worker-test",
        series_title="PR16 Worker Test",
        premise="An acoustic engineer locked inside her basement investigates a live tape.",
        tone_guide="Grounded enclosed psychological thriller.",
        total_planned_episodes=3,
        as_of_episode=0,
        characters={
            "Maya": CharacterProfile(
                name="Maya",
                role=CharacterRole.PROTAGONIST,
                voice_id="prof_maya_char_02",
                visual_signature="Charcoal coat and studio headphones",
            ),
            "Julian": CharacterProfile(
                name="Julian",
                role=CharacterRole.ANTAGONIST,
                voice_id="kokoro_am_michael",
                visual_signature="Slate trench coat and brass key ring",
            ),
        },
        facts={
            "key_copied": StoryFactSpec(
                fact_key="key_copied",
                summary="Julian copied the basement padlock key.",
                category=FactCategory.SECRET,
            ),
        },
        knowledge_history=(),
        outlines={
            1: EpisodeOutline(
                episode_number=1,
                title="Ep 1: The Hum",
                synopsis="Maya inspects the midnight recording inside the locked cellar.",
                hook_premise="The cassette deck starts playing at 2:14 AM.",
                cliffhanger_hook="The cellar latch clicks open.",
                featured_characters=("Maya", "Julian"),
                target_duration_sec=120,
            )
        },
        timeline_events=(),
        narrator_tts_provider="voicestudio" if with_narrator else None,
        narrator_tts_model="tts-1" if with_narrator else None,
        narrator_voice_profile_id="prof_narrator_01" if with_narrator else None,
        voice_seed=4242 if with_narrator else None,
        voice_instructions="calm low narration" if with_narrator else "",
        visual_continuity=None,  # Deliberately None to prove V2 still emits when narrator/dur set
        max_film_duration_sec=max_dur,
    )


def test_compile_package_emits_v2_without_visual_bible_when_narrator_or_duration_configured() -> None:
    snap = _make_snapshot(with_narrator=True, max_dur=240)
    draft = EpisodeScriptDraft(
        episode_number=1,
        title="Ep 1: The Hum",
        hook_line="At two fourteen AM the unplugged cassette deck clicked on.",
        target_duration_sec=120,
        beats=(
            ScriptBeat(
                scene_index=0,
                speaker="NARRATOR",
                narration_text="At two fourteen AM the basement cassette deck clicked on by itself.",
                visual_prompt="Cassette deck glowing red on concrete workbench",
                characters_present=("Maya",),
            ),
            ScriptBeat(
                scene_index=1,
                speaker="Maya",
                narration_text="Somebody copied my spare padlock key right beside this bench.",
                visual_prompt="Flashlight beam across brass shavings on concrete",
                characters_present=("Maya",),
            ),
            ScriptBeat(
                scene_index=2,
                speaker="Julian",
                narration_text="The cellar latch clicked open from inside the wall.",
                visual_prompt="Iron latch turning slowly in dark cellar shadows",
                characters_present=("Julian",),
            ),
        ),
        voice_id="llm_attempted_override",
        publish_title="The Basement Tape (Ep 1)",
    )
    pkg = compile_production_package(snapshot=snap, draft=draft)
    assert isinstance(pkg, ProductionPackageV2)
    assert pkg.visual_continuity is None
    assert pkg.narrator.tts_provider == "voicestudio"
    assert pkg.narrator.tts_model == "tts-1"
    assert pkg.narrator.voice_profile_id == "prof_narrator_01"
    assert pkg.narrator.voice_seed == 4242
    assert pkg.narrator.voice_instructions == "calm low narration"
    assert pkg.target_duration_sec == 120
    assert pkg.max_film_duration_sec == 240
    # Maya has a compatible VoiceStudio profile -> preserved in character_voices;
    # Julian has legacy kokoro_am_michael -> NOT injected into VoiceStudio package.
    assert "Maya" in pkg.character_voices
    assert pkg.character_voices["Maya"].voice_profile_id == "prof_maya_char_02"
    assert "Julian" not in pkg.character_voices


def test_pipeline_propagates_full_narrator_and_character_voice_config_to_voicestudio(
    tmp_path: Path,
) -> None:
    wav_bytes = _make_wav_bytes(sample_rate_hz=48_000, frames=48_000)
    captured_requests: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(
                200,
                json={"status": "ok", "version": "0.6.3", "engine": "omnivoice-gguf"},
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
                                                    "instructions": {"type": "string"},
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
                json=[
                    {"id": "prof_narrator_01", "name": "Narrator"},
                    {"id": "prof_maya_char_02", "name": "Maya"},
                ],
            )
        if req.url.path == "/v1/audio/speech":
            captured_requests.append(json.loads(req.content.decode()))
            return httpx.Response(200, content=wav_bytes)
        return httpx.Response(404)

    tts = VoiceStudioTTSAdapter(
        base_url="http://127.0.0.1:3900",
        model="omnivoice",
        speed=0.92,
        verify_profile_exists=True,
        transport=httpx.MockTransport(_handler),
    )
    tts.probe_capabilities()

    class _StopBeforeVisuals(SyntheticVisualAdapter):
        def generate_scene_visual(self, **kwargs: Any) -> Any:
            raise RuntimeError("tts_stage_complete")

    store = LocalObjectStorageAdapter(root_dir=tmp_path / "store")
    store.ensure_bucket()
    pipe = MediaProductionPipeline(
        tts=tts,
        aligner=ProportionalAlignmentAdapter(),
        visuals=_StopBeforeVisuals(),
        bgm=SyntheticBGMAdapter(),
        storage=store,
        duration_policy=FILM_DURATION_POLICY,
        allow_placeholder_visuals=True,
    )

    pkg = ProductionPackageV2(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        engine_type="FICTION",
        source_reference_id="pr16:voice-prop",
        hook_text="Hook.",
        scenes=(
            SceneDirectiveV2(
                scene_index=0,
                speaker="NARRATOR",
                narration_text="The basement door stood bolted from outside.",
                visual_prompt="Bolted iron door in dark cellar",
                min_duration_sec=2.5,
            ),
            SceneDirectiveV2(
                scene_index=1,
                speaker="Maya",
                narration_text="Someone filed a duplicate brass key right here.",
                visual_prompt="Brass filings beneath wall peg",
                min_duration_sec=2.5,
            ),
        ),
        audio_mix=AudioMixDirective(voice_id="prof_narrator_01"),
        narrator=NarratorVoiceConfig(
            tts_provider="voicestudio",
            tts_model="tts-1",
            voice_profile_id="prof_narrator_01",
            voice_seed=777,
            voice_instructions="low measured suspense",
        ),
        character_voices={
            "Maya": NarratorVoiceConfig(
                tts_provider="voicestudio",
                tts_model="tts-1",
                voice_profile_id="prof_maya_char_02",
                voice_seed=888,
                voice_instructions="tense urgent whisper",
            )
        },
        target_duration_sec=90,
        max_film_duration_sec=300,
        publish_metadata=PublishMetadata(title="Voice Propagation Test"),
    )

    with pytest.raises(RuntimeError, match="tts_stage_complete"):
        pipe.produce_package(
            package=pkg,
            production_run_id=uuid.uuid4(),
            work_dir=tmp_path / "work",
            prefer_qsv=False,
        )

    assert len(captured_requests) == 2
    assert captured_requests[0]["model"] == "tts-1"
    assert captured_requests[0]["voice"] == "prof_narrator_01"
    assert captured_requests[0]["seed"] == 777
    assert captured_requests[0]["instructions"] == "low measured suspense"
    assert captured_requests[0]["speed"] == pytest.approx(0.92)

    assert captured_requests[1]["model"] == "tts-1"
    assert captured_requests[1]["voice"] == "prof_maya_char_02"
    assert captured_requests[1]["seed"] == 888
    assert captured_requests[1]["instructions"] == "tense urgent whisper"


def test_worker_cli_policy_probing_and_provider_consistency_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_worker_cli_module()

    # 1. Worker duration policy defaults to FILM_DURATION_POLICY (300s cap) and rejects >300s
    default_pol = mod.build_worker_duration_policy()
    assert default_pol.max_total_duration_sec == 300.0
    assert default_pol.destination_max_durations_sec["youtube_shorts"] == 60.0
    assert default_pol.destination_max_durations_sec["film"] == 300.0

    with pytest.raises(ValidationGateError, match=r"300\.0"):
        mod.build_worker_duration_policy(301.0)

    # 2. Worker VoiceStudio preflight activates single-pass fallback when /profiles unsupported
    def _no_profiles_probe(self: VoiceStudioTTSAdapter) -> Any:
        from media_platform.adapters.media import VoiceStudioCapabilityReport

        rep = VoiceStudioCapabilityReport(
            base_url=self._base_url,
            reachable=True,
            active_engine="omnivoice-gguf",
            supports_persistent_profiles=False,
        )
        self._capabilities = rep
        return rep

    monkeypatch.setattr(VoiceStudioTTSAdapter, "probe_capabilities", _no_profiles_probe)
    fake_args = argparse.Namespace(
        tts="voicestudio",
        tts_speed=0.90,
        voicestudio_url="http://127.0.0.1:3900",
        voicestudio_model="tts-1",
        voice_seed=42,
        voice_instructions="calm",
        allow_unconditioned_alias=False,
        skip_voice_profile_verify=False,
        single_pass_narration=False,
        piper_model="",
        kokoro_model="",
        kokoro_voices="",
    )
    cfg = VisualProviderSettings(_env_file=None)  # type: ignore[call-arg]
    adapter, use_single_pass = mod.build_worker_tts_adapter(
        fake_args, cfg, probe_voicestudio=True
    )
    assert isinstance(adapter, VoiceStudioTTSAdapter)
    assert use_single_pass is True

    # 3. MediaRenderWorker rejects V2 package requesting kokoro when worker runs voicestudio
    worker = MediaRenderWorker(
        worker_id=uuid.uuid4(),
        bearer_token=SecretStr("a" * 40),
        session_factory=None,  # type: ignore[arg-type]
        job_queue=None,  # type: ignore[arg-type]
        worker_registry=None,  # type: ignore[arg-type]
        run_lifecycle=None,  # type: ignore[arg-type]
        pipeline=None,  # type: ignore[arg-type]
        scratch_dir=tmp_path,
        active_tts_provider="voicestudio",
    )
    kokoro_pkg = ProductionPackageV2(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        engine_type="FICTION",
        source_reference_id="mismatch:ep1",
        hook_text="Hook.",
        scenes=(
            SceneDirectiveV2(
                scene_index=0, narration_text="Line.", visual_prompt="Room.", min_duration_sec=2.0
            ),
        ),
        audio_mix=AudioMixDirective(voice_id="kokoro_am_onyx"),
        narrator=NarratorVoiceConfig(tts_provider="kokoro", voice_profile_id="kokoro_am_onyx"),
        publish_metadata=PublishMetadata(title="Mismatch Ep 1"),
    )
    with pytest.raises(ValidationGateError, match="requires tts_provider='kokoro'"):
        worker._enforce_package_narrator_provider(kokoro_pkg, {})


def test_fiction_engine_propagates_outline_target_duration_and_rejects_overlong_beat() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    registry = ModelProfileRegistry.from_yaml(repo_root / "config" / "model_profiles.yaml")
    snap = _make_snapshot(with_narrator=True, max_dur=300)

    # Beat with 100 words (~36.4s > 30s) must fail DeterministicContinuityValidator
    overlong_beat = ScriptBeat(
        scene_index=0,
        narration_text=" ".join(["word"] * 100),
        visual_prompt="Dark concrete cellar wall",
        characters_present=("Maya",),
    )
    bad_draft = EpisodeScriptDraft(
        episode_number=1,
        title="Ep 1",
        hook_line="The basement cassette deck clicked on at two fourteen AM.",
        beats=(
            overlong_beat,
            ScriptBeat(
                scene_index=1,
                narration_text="Short follow-up line in basement.",
                visual_prompt="Brass key on floor",
                characters_present=("Maya",),
            ),
            ScriptBeat(
                scene_index=2,
                narration_text="Final line as latch turns.",
                visual_prompt="Iron latch turning",
                characters_present=("Maya",),
            ),
        ),
        publish_title="Overlong Beat Test",
    )
    val_rep = DeterministicContinuityValidator().validate(snapshot=snap, draft=bad_draft)
    assert any(v.code == "BEAT_DURATION_EXCEEDED" for v in val_rep.violations)

    # Target duration (120s from outline) propagates onto draft & ProductionPackageV2
    valid_120s_draft = json.dumps(
        {
            "episode_number": 1,
            "title": "Ep 1: The Hum",
            "hook_line": "The basement cassette deck played my breathing from five minutes ago.",
            "beats": [
                {
                    "scene_index": i,
                    "speaker": "NARRATOR",
                    "narration_text": " ".join([f"clue{i}"] * 40),
                    "visual_prompt": f"Dark concrete cellar frame {i}",
                    "target_duration_sec": 15.0,
                    "characters_present": ["Maya"],
                }
                for i in range(7)
            ],
            "voice_id": "ignored_by_lock",
            "publish_title": "The Hum Inside The Locked Cellar",
            "publish_tags": ["thriller"],
        }
    )
    mock_llm = DeterministicMockLLMProvider(provider_name="mock", responses=[valid_120s_draft])
    svc = StructuredLLMService(
        providers={"mock": mock_llm},
        registry=registry,
        budget_enforcer=InMemoryBudgetPolicyEnforcer(allow_paid_inference=False),
    )
    repo = InMemoryStoryBibleRepository()
    from media_platform.engines.fiction import SeasonArcPlan

    sid = repo.create_series_from_arc(
        workspace_id=snap.workspace_id,
        channel_id=snap.channel_id,
        arc=SeasonArcPlan(
            series_slug=snap.series_slug,
            series_title=snap.series_title,
            premise=snap.premise,
            tone_guide=snap.tone_guide,
            characters=tuple(snap.characters.values()),
            initial_facts=tuple(snap.facts.values()),
            episodes=tuple(snap.outlines.values()),
            narrator_tts_provider="voicestudio",
            narrator_tts_model="tts-1",
            narrator_voice_profile_id="prof_narrator_01",
            max_film_duration_sec=300,
        ),
    )
    engine = FictionEngine(llm=svc, repository=repo)
    res = engine.generate_episode_package(
        workspace_id=snap.workspace_id,
        series_id=sid,
        episode_number=1,
        production_run_id=None,
        profile_name="mock_dev",
        use_cache=False,
    )
    assert isinstance(res.production_package, ProductionPackageV2)
    assert res.draft.target_duration_sec == 120
    assert res.production_package.target_duration_sec == 120


def test_contact_sheet_sets_pts_startpts_honest_relevance_source_and_qa_target_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Non-gray solid color frames must yield spatial color_std == 0.0
    solid_slate = bytes([0x1E, 0x24, 0x30]) * (_FRAME_BYTES // 3)
    slate_std, slate_flat, slate_edge, _ = _compute_frame_metrics(solid_slate)
    assert slate_std == 0.0
    assert slate_flat == 1.0
    assert slate_edge == 0.0

    solid_red = bytes([255, 0, 0]) * (_FRAME_BYTES // 3)
    red_std, _, _, _ = _compute_frame_metrics(solid_red)
    assert red_std == 0.0

    # 2. Generative provider relevance explicitly marked prompt_echo_only (NOT asset_metadata)
    dummy_png = tmp_path / "scene_00.png"
    dummy_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 256)
    spec = build_scene_visual_prompt(
        scene_index=0,
        visual_prompt="Dark concrete basement clock at 2:14 AM",
        narration_text="At two fourteen AM the basement clock glowed red.",
    )
    gen_vis = SceneVisualResult(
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
    score, source = evaluate_metadata_relevance(spec=spec, visual=gen_vis)
    assert score > 0.0
    assert source == "prompt_echo_only"

    stock_vis = gen_vis.model_copy(
        update={
            "source_provider": "pexels_video",
            "media_type": "video",
            "duration_sec": 4.0,
            "fps": 30.0,
            "provider_metadata": {"tags": ["basement", "clock", "dark"], "pexels_url": "dark-clock"},
        }
    )
    stock_score, stock_source = evaluate_metadata_relevance(spec=spec, visual=stock_vis)
    assert stock_score > 0.0
    assert stock_source == "asset_metadata"

    # 3. Contact sheet filtergraph applies setpts=PTS-STARTPTS before ass= overlay
    seen_filtergraphs: list[str] = []

    def _fake_subproc(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        fg = cmd[cmd.index("-filter_complex") + 1]
        seen_filtergraphs.append(fg)
        Path(cmd[-1]).write_bytes(b"\x89PNG\r\n\x1a\n" + b"1" * 128)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(
        "media_platform.production.visual_validation.run_cancellable_subprocess",
        _fake_subproc,
    )
    sheet_path = tmp_path / "sheet.png"
    manifest_path = tmp_path / "review.json"
    generate_visual_contact_sheet(
        visual_results=[stock_vis],
        output_path=sheet_path,
        prompt_specs=[spec],
        manifest_output_path=manifest_path,
    )
    assert seen_filtergraphs
    assert "setpts=PTS-STARTPTS,ass=" in seen_filtergraphs[0]
    review_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert review_doc["scenes"][0]["pixel_semantics_verified"] is False

    # 4. TechnicalQAGate warns on >30% target duration drift while still passing <=300s
    qa = TechnicalQAGate()
    probe = {
        "has_video": True,
        "has_audio": True,
        "width": 1080,
        "height": 1920,
        "fps": 30.0,
        "video_codec": "h264",
        "audio_codec": "aac",
        "audio_sample_rate_hz": 48000,
        "video_duration_sec": 35.0,
        "audio_duration_sec": 35.0,
    }
    report = qa.evaluate_parsed(
        probe=probe,
        integrated_lufs=-14.0,
        black_total_sec=0.0,
        silence_max_sec=0.0,
        target_duration_sec=120,
    )
    assert report.passed is True
    assert any("target_duration_sec" in w for w in report.warnings)

    # 5. V1 canonical hash contract remains completely unchanged
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    v1 = ProductionPackageV1(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="v1:compat",
        hook_text="Hook.",
        scenes=(SceneDirective(scene_index=0, narration_text="Line.", visual_prompt="Room."),),
        audio_mix=AudioMixDirective(voice_id="kokoro_af_heart"),
        publish_metadata=PublishMetadata(title="V1 Legacy"),
    )
    assert v1.schema_version == "1.0"
    assert len(v1.canonical_sha256()) == 64
