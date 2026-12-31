"""P0 End-to-End Real-Visual Acceptance Runner (3-Scene Thriller Verification).

Executes the exact 3-scene acceptance package:
  1. Nighttime clock scene ("two fourteen AM")
  2. Brass filings macro scene ("brass filings glittered")
  3. Cellar latch scene ("cellar latch clicked")

Supports ALL real providers (Open-Generative-AI `sd_cpp`, `muapi`, `open_gen_ai`, `wan2gp`,
`hybrid`, plus `veo`, `fal`, `pexels`, `local_footage`) and VoiceStudio/Kokoro/Piper TTS.
Strictly forbids synthetic geometric placeholders (`allow_placeholder_visuals=False`).

Usage:
    # Option 1 ($0.00 Open-Generative-AI local Vulkan sd.cpp + VoiceStudio):
    $env:VISUAL_PROVIDER="sd_cpp"
    uv run --active python scripts/run_real_visual_acceptance.py `
        --tts voicestudio --voice-id <SAVED_PROFILE> --tts-speed 0.94 --bgm-volume 0.10

    # Option 2 (Open-Generative-AI Hybrid: local sd_cpp keyframes + MuAPI I2V hero clips):
    $env:VISUAL_PROVIDER="hybrid"; $env:MUAPI_API_KEY="..."; $env:ALLOW_PAID_INFERENCE="true"
    uv run --active python scripts/run_real_visual_acceptance.py --tts voicestudio
"""

from __future__ import annotations

import argparse
import json
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from media_platform.adapters.media import (
    FasterWhisperAlignmentAdapter,
    KokoroOnnxTTSAdapter,
    PiperTTSAdapter,
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    VoiceStudioTTSAdapter,
    build_visual_adapter,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts.production_package import (
    AudioMixDirective,
    ProductionPackageV1,
    PublishMetadata,
    SceneDirective,
)
from media_platform.core.visual_config import VisualProviderSettings
from media_platform.ports.media import (
    ForcedAlignmentPort,
    TTSProviderPort,
    build_scene_visual_prompt,
)
from media_platform.production import FFmpegAudioMixer, MediaProductionPipeline

_ALL_VISUAL_CHOICES = (
    "sd_cpp",
    "muapi",
    "open_gen_ai",
    "wan2gp",
    "hybrid",
    "veo",
    "fal",
    "pexels",
    "local_footage",
)
_VIDEO_ONLY_PROVIDERS = frozenset({"veo", "fal", "pexels", "local_footage", "wan2gp"})


def build_acceptance_package(*, voice_id: str = "kokoro_am_onyx") -> ProductionPackageV1:
    """Build the 3-scene P0 real-footage acceptance package."""
    return ProductionPackageV1(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        engine_type="FICTION",
        source_reference_id="p0-acceptance:the-cellar-line",
        hook_text="The disconnected cellar phone left a voicemail at two fourteen AM.",
        scenes=(
            SceneDirective(
                scene_index=0,
                narration_text=(
                    "At two fourteen AM, the disconnected cellar phone rang once "
                    "and left a message in my own voice."
                ),
                visual_prompt=(
                    "Dark bedroom nightstand clock showing 2:14 AM in dim red nocturnal glow "
                    "with ominous late-night shadows"
                ),
                camera_motion="zoom_in",
                transition_in="cut",
                min_duration_sec=3.5,
            ),
            SceneDirective(
                scene_index=1,
                narration_text=(
                    "Fresh brass filings glittered beneath the deadbolt, "
                    "even though nobody else had a key."
                ),
                visual_prompt=(
                    "Macro cinematic close-up of glittering metallic brass filings and shavings "
                    "reflecting a flashlight beam beside a heavy metal deadbolt lock"
                ),
                camera_motion="pan_right",
                transition_in="fade",
                min_duration_sec=3.5,
            ),
            SceneDirective(
                scene_index=2,
                narration_text=(
                    "Then the cellar latch clicked open from the other side of the wall."
                ),
                visual_prompt=(
                    "Close-up of a heavy iron cellar door latch clicking and turning slowly "
                    "open in dark cold basement shadows"
                ),
                camera_motion="zoom_out",
                transition_in="dissolve",
                min_duration_sec=3.0,
            ),
        ),
        audio_mix=AudioMixDirective(
            voice_id=voice_id.strip() or "kokoro_am_onyx",
            bgm_mood="dark_tension",
            target_lufs=-14.0,
            subtitle_margin_v=440,
        ),
        publish_metadata=PublishMetadata(
            title="The Cellar Line - P0 Real Visual Acceptance",
            description="End-to-end verification with real scene-specific footage.",
            tags=("thriller", "shorts", "mystery"),
            contains_synthetic_media=True,
        ),
    )


def _build_tts(args: argparse.Namespace, visual_cfg: VisualProviderSettings) -> TTSProviderPort:
    speed = max(0.5, min(2.0, float(args.tts_speed)))
    if args.tts == "voicestudio":
        return VoiceStudioTTSAdapter(
            base_url=str(args.voicestudio_url or visual_cfg.voicestudio_base_url),
            model=str(args.voicestudio_model or visual_cfg.voicestudio_model),
            api_key=visual_cfg.voicestudio_api_key,
            speed=speed,
        )
    if args.tts == "piper":
        if not args.piper_model:
            raise SystemExit("--piper-model is required with --tts=piper.")
        return PiperTTSAdapter(
            model_path=Path(args.piper_model),
            length_scale=round(1.0 / speed, 3),
        )
    if args.tts == "kokoro":
        if not args.kokoro_model or not args.kokoro_voices:
            raise SystemExit("--kokoro-model and --kokoro-voices are required with --tts=kokoro.")
        return KokoroOnnxTTSAdapter(
            model_path=Path(args.kokoro_model),
            voices_path=Path(args.kokoro_voices),
            speed=speed,
        )
    return SyntheticTTSAdapter()


def _build_aligner(args: argparse.Namespace) -> ForcedAlignmentPort:
    if args.aligner == "whisper":
        return FasterWhisperAlignmentAdapter(model_size=str(args.whisper_model))
    return ProportionalAlignmentAdapter()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P0 Real-Visual End-to-End Acceptance Runner.")
    parser.add_argument(
        "--visuals",
        choices=_ALL_VISUAL_CHOICES,
        default="",
        help="Real visual provider (or set VISUAL_PROVIDER env var).",
    )
    parser.add_argument("--visual-model", default="")
    parser.add_argument("--visual-local-dir", default="")
    parser.add_argument(
        "--tts",
        choices=("voicestudio", "kokoro", "piper", "synthetic"),
        default="synthetic",
    )
    parser.add_argument(
        "--voice-id",
        default="kokoro_am_onyx",
        help="Narrator voice ID (default: kokoro_am_onyx; override for VoiceStudio).",
    )
    parser.add_argument(
        "--tts-speed",
        type=float,
        default=0.94,
        help="Narration speaking speed multiplier (default: 0.94 for deliberate thriller pacing).",
    )
    parser.add_argument(
        "--bgm-volume",
        type=float,
        default=0.10,
        help="Background music gain before sidechain ducking (default: 0.10; 0.0 mutes BGM).",
    )
    parser.add_argument("--voicestudio-url", default="")
    parser.add_argument("--voicestudio-model", default="")
    parser.add_argument("--piper-model", default="")
    parser.add_argument("--kokoro-model", default="")
    parser.add_argument("--kokoro-voices", default="")
    parser.add_argument("--aligner", choices=("proportional", "whisper"), default="proportional")
    parser.add_argument("--whisper-model", default="base.en")
    parser.add_argument("--out-dir", default="./scratch/p0_acceptance")
    parser.add_argument("--no-qsv", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    base_cfg = VisualProviderSettings()
    overrides: dict[str, object] = {}
    if args.visual_model:
        overrides["visual_model"] = str(args.visual_model)
    if args.visual_local_dir:
        overrides["visual_local_dir"] = Path(args.visual_local_dir)
    visual_cfg = base_cfg.model_copy(update=overrides)
    selected = (
        str(args.visuals) if args.visuals else (visual_cfg.visual_provider or "")
    ).strip().lower()
    visuals = build_visual_adapter(
        provider=selected or None,
        settings=visual_cfg,
        app_env="production",
        allow_synthetic=False,
    )

    out_root = Path(args.out_dir).resolve()
    storage = LocalObjectStorageAdapter(
        root_dir=out_root / "object_store",
        bucket="p0-acceptance",
    )
    storage.ensure_bucket()

    require_video = selected in _VIDEO_ONLY_PROVIDERS or (
        selected in {"muapi", "open_gen_ai"} and visual_cfg.muapi_mode != "t2i"
    )
    pipeline = MediaProductionPipeline(
        tts=_build_tts(args, visual_cfg),
        aligner=_build_aligner(args),
        visuals=visuals,
        bgm=SyntheticBGMAdapter(),
        storage=storage,
        audio_mixer=FFmpegAudioMixer(bgm_volume=max(0.0, float(args.bgm_volume))),
        allow_placeholder_visuals=False,
        require_video_visuals=require_video,
        platform_git_sha="p0-real-visuals",
    )

    pkg = build_acceptance_package(voice_id=str(args.voice_id))
    run_id = uuid.uuid4()
    run_dir = out_root / f"run_{run_id.hex[:8]}"
    result = pipeline.produce_package(
        package=pkg,
        production_run_id=run_id,
        work_dir=run_dir,
        prefer_qsv=not args.no_qsv,
    )

    scene_records: list[dict[str, Any]] = []
    val_by_idx = (
        {r.scene_index: r for r in result.visual_validation.scene_reports}
        if result.visual_validation is not None
        else {}
    )
    for scene, vis in zip(pkg.scenes, result.scene_visual_results, strict=True):
        spec = build_scene_visual_prompt(
            scene_index=scene.scene_index,
            visual_prompt=scene.visual_prompt,
            narration_text=scene.narration_text,
            camera_motion=scene.camera_motion,
            target_duration_sec=scene.min_duration_sec,
            scene_context=pkg.hook_text,
        )
        vrep = val_by_idx.get(scene.scene_index)
        scene_records.append(
            {
                "scene_index": scene.scene_index,
                "narration": scene.narration_text,
                "scene_description": scene.visual_prompt,
                "visual_request": {
                    "cinematic_prompt": spec.cinematic_prompt,
                    "search_queries": list(spec.search_queries),
                    "expected_keywords": list(spec.expected_keywords),
                },
                "provider_result": {
                    "source_provider": vis.source_provider,
                    "model_id": vis.model_id,
                    "provider_asset_id": vis.provider_asset_id,
                    "media_type": vis.media_type,
                    "width": vis.width,
                    "height": vis.height,
                    "duration_sec": vis.duration_sec,
                    "fps": vis.fps,
                    "sha256_hash": vis.sha256_hash,
                    "stored_asset_path": str(vis.asset_path),
                    "provider_metadata": vis.provider_metadata,
                },
                "validation": vrep.model_dump(mode="json") if vrep is not None else None,
            }
        )

    report_payload = {
        "production_run_id": str(run_id),
        "final_video_path": str(result.final_video_path),
        "final_video_sha256": result.final_video_ref.sha256_hash,
        "contact_sheet_path": str(result.contact_sheet_path),
        "manifest_sha256": result.manifest_sha256,
        "qa_report": result.qa_report.model_dump(mode="json"),
        "scenes": scene_records,
    }
    report_path = run_dir / "output" / "acceptance_report.json"
    report_path.write_text(
        json.dumps(report_payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    print("\n=== P0 Real-Visual End-to-End Acceptance Report ===\n")
    for rec in scene_records:
        pr = rec["provider_result"]
        val = rec["validation"] or {}
        print(f"Scene {rec['scene_index']}:")
        print(f"  Narration     : {rec['narration']}")
        print(f"  Description   : {rec['scene_description']}")
        print(f"  Provider/Asset: {pr['source_provider']} ({pr['provider_asset_id']})")
        print(f"  Stored Path   : {pr['stored_asset_path']}")
        print(
            f"  Metadata      : {pr['width']}x{pr['height']} ({pr['media_type']}) "
            f"| motion={val.get('motion_score')} "
            f"| relevance={val.get('semantic_relevance_score')} "
            f"({val.get('relevance_evidence_source')})"
        )
    print(f"\nFinal MP4        : {result.final_video_path}")
    print(f"Contact Sheet    : {result.contact_sheet_path}")
    print(f"Acceptance JSON  : {report_path}")
    print(
        f"QA Passed        : {result.qa_report.passed} "
        f"(sync={result.qa_report.av_sync_delta_ms}ms, lufs={result.qa_report.integrated_lufs})\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
