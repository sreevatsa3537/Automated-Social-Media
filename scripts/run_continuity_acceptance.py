"""PR #15 Live Preflight, Speaker-Consistency, and 60s Causal Continuity Acceptance Runner.

Supports three live local verification modes (zero synthetic visual fallback):
1. `--probe-only`: Probes live VoiceStudio (`/health`, `/openapi.json`, `/profiles`) and
   installed `sd-cli --help` capabilities without assuming undocumented fields or flags.
2. `--voice-consistency-test`: Generates 4 consecutive narration segments with the explicitly
   selected VoiceStudio saved profile (or single-pass fallback) for speaker-consistency review.
3. Default (`--run-60s-film`): Renders a fresh ~60-second causal thriller (`ProductionPackageV2`)
   with one locked narrator, one primary location, explicit night/interior locks, recurring
   character & prop states, real `sd_cpp` keyframes, FFmpeg render, QA gate (<=300s), and
   annotated continuity contact sheet + JSON sidecar.

Usage:
    # 1. Preflight capability check (VoiceStudio + sd-cli)
    uv run --active python scripts/run_continuity_acceptance.py --probe-only

    # 2. Four-segment speaker-consistency check
    uv run --active python scripts/run_continuity_acceptance.py \\
        --voice-consistency-test --voice-profile-id "<SAVED_PROFILE_ID>"

    # 3. Full 60-second causal continuity film render
    $env:VISUAL_PROVIDER="sd_cpp"
    uv run --active python scripts/run_continuity_acceptance.py \\
        --voice-profile-id "<SAVED_PROFILE_ID>" --tts-speed 0.94 --bgm-volume 0.10
"""

from __future__ import annotations

import argparse
import json
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from media_platform.adapters.media import (
    FasterWhisperAlignmentAdapter,
    KokoroOnnxTTSAdapter,
    PiperTTSAdapter,
    ProportionalAlignmentAdapter,
    StableDiffusionCppAdapter,
    SyntheticBGMAdapter,
    VoiceStudioTTSAdapter,
    build_visual_adapter,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts import (
    AudioMixDirective,
    NarratorVoiceConfig,
    ProductionPackageV2,
    PropStateSnapshot,
    PublishMetadata,
    SceneContinuityMetadata,
    SceneDirectiveV2,
    VisualContinuitySpec,
)
from media_platform.core.visual_config import VisualProviderSettings
from media_platform.ports.media import ForcedAlignmentPort, TTSProviderPort
from media_platform.production import (
    FILM_DURATION_POLICY,
    FFmpegAudioMixer,
    MediaProductionPipeline,
)


def build_60s_causal_thriller_package(
    *,
    tts_provider: str,
    tts_model: str,
    voice_profile_id: str,
    voice_seed: int | None = None,
    voice_instructions: str = "",
) -> ProductionPackageV2:
    """Build a tightly plotted 8-scene (~60s) causal single-location thriller (v2 contract)."""
    bible = VisualContinuitySpec(
        primary_location_id="basement_archive_room",
        primary_location_description=(
            "Windowless poured-concrete basement archive room with a bolted steel exit door "
            "and metal shelving"
        ),
        environment_type="interior",
        time_of_day="night",
        lighting_source="single narrow handheld LED flashlight and dim crimson breaker LED",
        lighting_direction="angled side beam casting long shadows across damp concrete",
        lighting_intensity_and_temp="low-key cold 5600K beam in near-total nocturnal darkness",
        lighting_palette="deep charcoal shadows, cold slate blue, dim crimson LED accent",
        color_grade="desaturated 35mm analog noir cinema still",
        cinematic_style_anchor="claustrophobic enclosed basement thriller cinematography",
        character_visual_signatures={
            "Maya": (
                "Woman in damp charcoal raincoat wearing silver studio headphones around her neck"
            ),
        },
        recurring_environment_details=(
            "damp poured concrete walls",
            "overhead rusted copper water pipe",
            "bolted steel cellar door",
        ),
        recurring_prop_descriptions={
            "cassette_deck": "weathered black portable analog cassette recorder with red LED",
            "brass_key": "scratched brass padlock key on faded red plastic tag",
        },
        forbidden_visual_elements=(
            "daylight",
            "sunlight",
            "outside of house",
            "house exterior",
            "outdoor street",
            "blue sky",
            "trees",
        ),
        series_visual_seed=842100,
    )

    def _cont(
        *,
        cassette_state: str,
        key_state: str,
        key_holder: str | None = None,
        ref_scene: int | None = 0,
    ) -> SceneContinuityMetadata:
        return SceneContinuityMetadata(
            location_id="basement_archive_room",
            location_description=bible.primary_location_description,
            environment_type="interior",
            time_of_day="night",
            characters_present=("Maya",),
            prop_states=(
                PropStateSnapshot(
                    prop_id="cassette_deck",
                    description=bible.recurring_prop_descriptions["cassette_deck"],
                    location_id="basement_archive_room",
                    state=cassette_state,
                    holder="Maya",
                ),
                PropStateSnapshot(
                    prop_id="brass_key",
                    description=bible.recurring_prop_descriptions["brass_key"],
                    location_id="basement_archive_room",
                    state=key_state,
                    holder=key_holder,
                ),
            ),
            reference_scene_index=ref_scene,
        )

    scenes = (
        SceneDirectiveV2(
            scene_index=0,
            narration_text=(
                "At two fourteen AM, the cassette deck on my basement bench clicked play "
                "and replayed my own panicked breathing from five minutes ago."
            ),
            visual_prompt=(
                "Close-up of weathered black analog cassette recorder spinning on a dusty "
                "wooden basement workbench with glowing red indicator LED"
            ),
            camera_motion="zoom_in",
            transition_in="cut",
            min_duration_sec=6.0,
            continuity=_cont(cassette_state="playing tape", key_state="missing", ref_scene=None),
        ),
        SceneDirectiveV2(
            scene_index=1,
            narration_text=(
                "I bolted for the steel cellar exit because my asthma inhaler was upstairs "
                "and the heavy iron deadbolt had been locked from outside."
            ),
            visual_prompt=(
                "Woman in damp charcoal raincoat pressing her hand against a bolted steel "
                "basement exit door under a narrow cold flashlight beam"
            ),
            camera_motion="pan_right",
            transition_in="fade",
            min_duration_sec=6.0,
            continuity=_cont(cassette_state="playing tape", key_state="missing"),
        ),
        SceneDirectiveV2(
            scene_index=2,
            narration_text=(
                "Sweeping my flashlight across the wall peg where the spare brass key hung, "
                "I found only fresh brass filings sparkling on concrete."
            ),
            visual_prompt=(
                "Macro shot of empty iron wall peg above glittering fresh brass metal filings "
                "scattered on damp concrete basement floor in flashlight beam"
            ),
            camera_motion="zoom_in",
            transition_in="cut",
            min_duration_sec=6.0,
            continuity=_cont(cassette_state="playing tape", key_state="filed and taken"),
        ),
        SceneDirectiveV2(
            scene_index=3,
            narration_text=(
                "Someone had filed a copy of my basement padlock key right beside this bench, "
                "meaning they planned to trap me before sunrise."
            ),
            visual_prompt=(
                "Close-up of a metal hand file resting beside fine gold brass dust on the "
                "concrete basement workbench under cold directional flashlight"
            ),
            camera_motion="pan_left",
            transition_in="fade",
            min_duration_sec=6.0,
            continuity=_cont(cassette_state="playing tape", key_state="filed and taken"),
        ),
        SceneDirectiveV2(
            scene_index=4,
            narration_text=(
                "I stopped the cassette and rewound ten seconds, listening through my silver "
                "headphones for the metallic scrape of the outer deadbolt."
            ),
            visual_prompt=(
                "Woman in charcoal raincoat holding silver studio headphones over her ears "
                "beside the spinning cassette deck in dim concrete cellar"
            ),
            camera_motion="zoom_in",
            transition_in="dissolve",
            min_duration_sec=6.0,
            continuity=_cont(cassette_state="rewinding", key_state="filed and taken"),
        ),
        SceneDirectiveV2(
            scene_index=5,
            narration_text=(
                "Instead of hallway traffic, the recording carried the unmistakable sixty-hertz "
                "buzz of the red breaker panel directly behind my boots."
            ),
            visual_prompt=(
                "Low-angle shot of rusted steel basement electrical breaker panel with a dim "
                "glowing crimson status LED on damp concrete wall"
            ),
            camera_motion="zoom_out",
            transition_in="cut",
            min_duration_sec=6.0,
            continuity=_cont(cassette_state="playing loud", key_state="filed and taken"),
        ),
        SceneDirectiveV2(
            scene_index=6,
            narration_text=(
                "My breath caught as I switched off my flashlight so they could not track me, "
                "realizing the tape was recorded inside this room."
            ),
            visual_prompt=(
                "Woman in charcoal raincoat clicking off her handheld flashlight inside dark "
                "concrete basement lit only by faint red breaker panel glow"
            ),
            camera_motion="zoom_in",
            transition_in="fade",
            min_duration_sec=6.0,
            continuity=_cont(cassette_state="stopped", key_state="hidden inside room"),
        ),
        SceneDirectiveV2(
            scene_index=7,
            narration_text=(
                "Then the missing brass key on its red plastic tag slid across the concrete "
                "from behind the metal shelves right to my boots."
            ),
            visual_prompt=(
                "Dramatic close-up of a scratched brass padlock key on a faded red plastic tag "
                "resting on dark wet concrete cellar floor beside boots in dim red glow"
            ),
            camera_motion="zoom_out",
            transition_in="dissolve",
            min_duration_sec=6.0,
            continuity=_cont(cassette_state="stopped", key_state="slid across concrete floor"),
        ),
    )

    return ProductionPackageV2(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        engine_type="FICTION",
        source_reference_id="pr15-acceptance:basement-archive-60s",
        hook_text="At two fourteen AM, my basement cassette deck replayed my own breathing.",
        scenes=scenes,
        audio_mix=AudioMixDirective(
            voice_id=voice_profile_id,
            bgm_mood="dark_tension",
            target_lufs=-14.0,
            subtitle_margin_v=440,
        ),
        narrator=NarratorVoiceConfig(
            tts_provider=tts_provider,
            tts_model=tts_model,
            voice_profile_id=voice_profile_id,
            voice_seed=voice_seed,
            voice_instructions=voice_instructions,
        ),
        visual_continuity=bible,
        target_duration_sec=60,
        max_film_duration_sec=300,
        publish_metadata=PublishMetadata(
            title="The Tape Was Recorded Inside My Locked Basement",
            description="60-second causal continuity acceptance test.",
            tags=("thriller", "shorts", "mystery"),
            contains_synthetic_media=True,
        ),
    )


def _run_preflight_probes(cfg: VisualProviderSettings, args: argparse.Namespace) -> dict[str, Any]:
    vs = VoiceStudioTTSAdapter(
        base_url=str(args.voicestudio_url or cfg.voicestudio_base_url),
        model=str(args.voicestudio_model or cfg.voicestudio_model),
        api_key=cfg.voicestudio_api_key,
    )
    vs_caps = vs.probe_capabilities().model_dump(mode="json")

    sd_report: dict[str, Any]
    try:
        sd = StableDiffusionCppAdapter(
            model_path=cfg.sd_cpp_model,
            sd_cli_bin=cfg.sd_cpp_bin,
            local_ai_dir=cfg.open_generative_ai_local_ai_dir,
        )
        setup = sd.validate_setup()
        sd_report = {
            "setup": setup,
            "capabilities": sd.probe_capabilities().model_dump(mode="json"),
        }
    except Exception as exc:
        sd_report = {"available": False, "error": str(exc)}

    return {"voicestudio": vs_caps, "sd_cpp": sd_report}


def _build_tts(args: argparse.Namespace, cfg: VisualProviderSettings) -> TTSProviderPort:
    speed = max(0.5, min(2.0, float(args.tts_speed)))
    if args.tts == "voicestudio":
        vs = VoiceStudioTTSAdapter(
            base_url=str(args.voicestudio_url or cfg.voicestudio_base_url),
            model=str(args.voicestudio_model or cfg.voicestudio_model),
            api_key=cfg.voicestudio_api_key,
            speed=speed,
            seed=args.voice_seed,
            instructions=str(args.voice_instructions or ""),
            allow_unconditioned_alias=bool(args.allow_unconditioned_alias),
            verify_profile_exists=not bool(args.skip_profile_verify),
        )
        vs.probe_capabilities()
        return vs
    if args.tts == "kokoro":
        if not args.kokoro_model or not args.kokoro_voices:
            raise SystemExit("--kokoro-model and --kokoro-voices are required with --tts=kokoro.")
        return KokoroOnnxTTSAdapter(
            model_path=Path(args.kokoro_model),
            voices_path=Path(args.kokoro_voices),
            speed=speed,
        )
    if args.tts == "piper":
        if not args.piper_model:
            raise SystemExit("--piper-model is required with --tts=piper.")
        return PiperTTSAdapter(
            model_path=Path(args.piper_model),
            length_scale=round(1.0 / speed, 3),
        )
    raise SystemExit(f"Unsupported --tts provider: {args.tts}")


def _build_aligner(args: argparse.Namespace) -> ForcedAlignmentPort:
    if args.aligner == "whisper":
        return FasterWhisperAlignmentAdapter(
            model_size=str(args.whisper_model),
            fallback_on_mismatch=True,
        )
    return ProportionalAlignmentAdapter()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="PR #15 Live Preflight, Speaker-Consistency & 60s Continuity Acceptance CLI."
    )
    parser.add_argument("--probe-only", action="store_true", help="Probe VoiceStudio & sd-cli only.")
    parser.add_argument(
        "--voice-consistency-test",
        action="store_true",
        help="Generate 4 consecutive narration segments to check speaker consistency.",
    )
    parser.add_argument("--tts", choices=("voicestudio", "kokoro", "piper"), default="voicestudio")
    parser.add_argument("--voicestudio-url", default="")
    parser.add_argument("--voicestudio-model", default="")
    parser.add_argument("--voice-profile-id", default="", help="Explicit saved voice profile ID/name.")
    parser.add_argument("--voice-seed", type=int, default=None)
    parser.add_argument("--voice-instructions", default="")
    parser.add_argument("--allow-unconditioned-alias", action="store_true")
    parser.add_argument("--skip-profile-verify", action="store_true")
    parser.add_argument("--single-pass-narration", action="store_true")
    parser.add_argument("--tts-speed", type=float, default=0.94)
    parser.add_argument("--bgm-volume", type=float, default=0.10)
    parser.add_argument("--kokoro-model", default="")
    parser.add_argument("--kokoro-voices", default="")
    parser.add_argument("--piper-model", default="")
    parser.add_argument("--aligner", choices=("proportional", "whisper"), default="proportional")
    parser.add_argument("--whisper-model", default="base.en")
    parser.add_argument("--visuals", default="sd_cpp")
    parser.add_argument("--out-dir", default="./scratch/pr15_acceptance")
    parser.add_argument("--no-qsv", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    cfg = VisualProviderSettings()

    if args.probe_only:
        report = _run_preflight_probes(cfg, args)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    voice_id = str(args.voice_profile_id).strip()
    if not voice_id:
        raise SystemExit(
            "--voice-profile-id is required. Run `--probe-only` first to list saved profiles."
        )

    tts = _build_tts(args, cfg)
    out_root = Path(args.out_dir).resolve()

    if args.voice_consistency_test:
        run_dir = out_root / f"voice_check_{uuid.uuid4().hex[:8]}"
        run_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            "At two fourteen AM, the basement cassette deck clicked play on its own.",
            "Fresh brass filings glittered on the concrete directly below the empty hook.",
            "Rewinding ten seconds revealed the sixty hertz hum of the red breaker panel.",
            "Then the missing brass key slid across the dark floor right to my boots.",
        ]
        segments: list[dict[str, Any]] = []
        for idx, line in enumerate(lines):
            res = tts.synthesize(
                text=line,
                voice_id=voice_id,
                output_path=run_dir / f"seg_{idx:02d}.wav",
            )
            segments.append(
                {
                    "segment_index": idx,
                    "audio_path": str(res.audio_path),
                    "duration_sec": round(res.duration_sec, 3),
                    "provider": res.source_provider,
                    "model_id": res.model_id,
                    "voice_profile_id": res.voice_profile_id,
                    "generation_params": res.generation_params,
                }
            )
        print(json.dumps({"voice_profile_id": voice_id, "segments": segments}, indent=2))
        return 0

    t0 = time.perf_counter()
    visuals = build_visual_adapter(
        provider=str(args.visuals or cfg.visual_provider or "sd_cpp"),
        settings=cfg,
        app_env="production",
        allow_synthetic=False,
    )
    storage = LocalObjectStorageAdapter(
        root_dir=out_root / "object_store",
        bucket="pr15-acceptance",
    )
    storage.ensure_bucket()

    pipeline = MediaProductionPipeline(
        tts=tts,
        aligner=_build_aligner(args),
        visuals=visuals,
        bgm=SyntheticBGMAdapter(),
        storage=storage,
        duration_policy=FILM_DURATION_POLICY,
        audio_mixer=FFmpegAudioMixer(bgm_volume=max(0.0, float(args.bgm_volume))),
        allow_placeholder_visuals=False,
        require_video_visuals=False,
        continuous_narration_fallback=bool(args.single_pass_narration),
        platform_git_sha="pr15-continuity",
    )
    pkg = build_60s_causal_thriller_package(
        tts_provider=str(args.tts),
        tts_model=str(args.voicestudio_model or cfg.voicestudio_model),
        voice_profile_id=voice_id,
        voice_seed=args.voice_seed,
        voice_instructions=str(args.voice_instructions or ""),
    )
    run_id = uuid.uuid4()
    run_dir = out_root / f"run_{run_id.hex[:8]}"
    result = pipeline.produce_package(
        package=pkg,
        production_run_id=run_id,
        work_dir=run_dir,
        prefer_qsv=not args.no_qsv,
        destination="film",
    )
    elapsed = round(time.perf_counter() - t0, 2)
    summary = {
        "production_run_id": str(run_id),
        "elapsed_sec": elapsed,
        "package_schema_version": pkg.schema_version,
        "voice_profile_id": pkg.narrator.voice_profile_id,
        "video_duration_sec": result.qa_report.video_duration_sec,
        "audio_duration_sec": result.qa_report.audio_duration_sec,
        "av_sync_delta_ms": result.qa_report.av_sync_delta_ms,
        "integrated_lufs": result.qa_report.integrated_lufs,
        "qa_passed": result.qa_report.passed,
        "semantic_audit_status": (
            result.visual_semantic_audit.status if result.visual_semantic_audit else "UNVERIFIED"
        ),
        "final_mp4": str(result.final_video_path),
        "contact_sheet": str(result.contact_sheet_path),
        "contact_sheet_review_json": str(result.contact_sheet_manifest_path),
    }
    report_path = run_dir / "output" / "acceptance_report.json"
    report_path.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
