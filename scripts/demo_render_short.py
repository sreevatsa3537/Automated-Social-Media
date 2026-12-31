"""Zero-DB CLI rendering a real 9:16 MP4 Short with genuine scene-specific visuals.

NEVER falls back to synthetic geometric placeholders. Supports Open-Generative-AI (`sd_cpp`,
`muapi`, `open_gen_ai`, `wan2gp`, `hybrid`), `veo`, `fal`, `pexels`, `local_footage`, and
VoiceStudio/Kokoro/Piper TTS.

Usage:
    $env:VISUAL_PROVIDER="sd_cpp"
    uv run --active python scripts/demo_render_short.py --tts voicestudio --bgm-volume 0.10

    $env:VISUAL_PROVIDER="pexels"; $env:PEXELS_API_KEY="..."
    uv run --active python scripts/demo_render_short.py
"""

from __future__ import annotations

import argparse
import uuid
from collections.abc import Sequence
from pathlib import Path

from media_platform.adapters.media import (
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
from media_platform.ports.media import TTSProviderPort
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


def _build_sample_package(*, voice_id: str = "kokoro_am_onyx") -> ProductionPackageV1:
    return ProductionPackageV1(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        engine_type="FICTION",
        source_reference_id="the-13th-voicemail:ep-001",
        hook_text="The disconnected cellar phone left a voicemail at two fourteen AM.",
        scenes=(
            SceneDirective(
                scene_index=0,
                narration_text=(
                    "The disconnected cellar phone rang once at two fourteen AM, "
                    "and left a message in my own voice."
                ),
                visual_prompt=(
                    "Dim bedroom nightstand with a glowing red digital clock reading 2:14 AM "
                    "beside a dark hallway phone, nocturnal noir shadows"
                ),
                camera_motion="zoom_in",
                transition_in="cut",
                min_duration_sec=3.0,
            ),
            SceneDirective(
                scene_index=1,
                narration_text=(
                    "Fresh brass filings glittered beneath the deadbolt, "
                    "even though nobody else had a key."
                ),
                visual_prompt=(
                    "Macro cinematic close-up of glittering metallic brass filings and dust "
                    "under a narrow flashlight beam beside a steel door deadbolt"
                ),
                camera_motion="pan_right",
                transition_in="fade",
                min_duration_sec=3.0,
            ),
            SceneDirective(
                scene_index=2,
                narration_text=(
                    "Then the cellar latch clicked open from the other side of the wall."
                ),
                visual_prompt=(
                    "Close-up of an iron cellar door latch clicking and turning slowly "
                    "in cold dark basement shadows"
                ),
                camera_motion="zoom_out",
                transition_in="dissolve",
                min_duration_sec=2.5,
            ),
        ),
        audio_mix=AudioMixDirective(
            voice_id=voice_id.strip() or "kokoro_am_onyx",
            bgm_mood="dark_tension",
            target_lufs=-14.0,
            subtitle_margin_v=440,
        ),
        publish_metadata=PublishMetadata(
            title="The 13th Voicemail - Ep 1: The Cellar Line",
            description="Serialized psychological thriller Short with real scene visuals.",
            tags=("thriller", "shorts", "mystery"),
            contains_synthetic_media=True,
        ),
    )


def _build_tts(args: argparse.Namespace, cfg: VisualProviderSettings) -> TTSProviderPort:
    speed = max(0.5, min(2.0, float(args.tts_speed)))
    if args.tts == "voicestudio":
        return VoiceStudioTTSAdapter(
            base_url=str(args.voicestudio_url or cfg.voicestudio_base_url),
            model=str(args.voicestudio_model or cfg.voicestudio_model),
            api_key=cfg.voicestudio_api_key,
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local deterministic MP4 render CLI requiring real scene-specific visuals."
    )
    parser.add_argument(
        "--visuals",
        choices=_ALL_VISUAL_CHOICES,
        default="",
        help="Real visual provider (or set VISUAL_PROVIDER env var; synthetic is forbidden).",
    )
    parser.add_argument("--visual-model", default="", help="Optional model ID override.")
    parser.add_argument("--visual-local-dir", default="", help="Local directory for local_footage.")
    parser.add_argument(
        "--tts",
        choices=("voicestudio", "kokoro", "piper", "synthetic"),
        default="synthetic",
    )
    parser.add_argument("--voice-id", default="kokoro_am_onyx")
    parser.add_argument("--tts-speed", type=float, default=0.94)
    parser.add_argument("--bgm-volume", type=float, default=0.10)
    parser.add_argument("--voicestudio-url", default="")
    parser.add_argument("--voicestudio-model", default="")
    parser.add_argument("--piper-model", default="")
    parser.add_argument("--kokoro-model", default="")
    parser.add_argument("--kokoro-voices", default="")
    parser.add_argument(
        "--out-dir",
        default="./scratch/demo_render",
        help="Scratch output directory for rendered MP4, contact sheet, and manifest.",
    )
    parser.add_argument(
        "--no-qsv",
        action="store_true",
        help="Skip Intel Quick Sync probe and encode directly with libx264.",
    )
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

    work_dir = Path(args.out_dir).resolve()
    store_dir = work_dir / "local_object_store"
    storage = LocalObjectStorageAdapter(root_dir=store_dir, bucket="local-demo")
    storage.ensure_bucket()

    require_video = selected in _VIDEO_ONLY_PROVIDERS or (
        selected in {"muapi", "open_gen_ai"} and visual_cfg.muapi_mode != "t2i"
    )
    pipeline = MediaProductionPipeline(
        tts=_build_tts(args, visual_cfg),
        aligner=ProportionalAlignmentAdapter(),
        visuals=visuals,
        bgm=SyntheticBGMAdapter(),
        storage=storage,
        audio_mixer=FFmpegAudioMixer(bgm_volume=max(0.0, float(args.bgm_volume))),
        allow_placeholder_visuals=False,
        require_video_visuals=require_video,
        platform_git_sha="real-visual-demo",
    )

    package = _build_sample_package(voice_id=str(args.voice_id))
    run_id = uuid.uuid4()
    result = pipeline.produce_package(
        package=package,
        production_run_id=run_id,
        work_dir=work_dir / f"run_{run_id.hex[:8]}",
        prefer_qsv=not args.no_qsv,
    )

    qa = result.qa_report
    print("\n=== Deterministic Media Production Demo (Real Visuals Verified) ===\n")
    print(f"Final MP4       : {result.final_video_path}")
    print(f"Contact Sheet   : {result.contact_sheet_path}")
    print(f"Video Encoder   : {result.render_result.video_encoder}")
    print(f"Resolution/FPS  : {qa.width}x{qa.height} @ {qa.fps:.2f} fps")
    print(f"Duration (V/A)  : {qa.video_duration_sec:.3f}s / {qa.audio_duration_sec:.3f}s")
    print(f"A/V Sync Delta  : {qa.av_sync_delta_ms:.2f} ms (limit < 100.0 ms)")
    print(f"Integrated LUFS : {qa.integrated_lufs} LUFS (target -14.0 LUFS)")
    print(f"QA Passed       : {qa.passed}")
    vis_ok = result.visual_validation.passed if result.visual_validation else False
    print(f"Visual Validated: {vis_ok}")
    for vis in result.scene_visual_results:
        print(
            f"  Scene {vis.scene_index}: provider={vis.source_provider} "
            f"asset={vis.provider_asset_id} {vis.width}x{vis.height} "
            f"({vis.media_type}) -> {vis.asset_path}"
        )
    print(f"Video SHA-256   : {result.final_video_ref.sha256_hash}")
    print(f"Manifest SHA-256: {result.manifest_sha256}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
