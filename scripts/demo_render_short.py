"""Zero-DB CLI rendering a real 9:16 MP4 Short with genuine scene-specific video footage.

NEVER falls back to synthetic geometric placeholders. Requires a real configured visual provider
(`--visuals pexels|veo|fal|local_footage` or `VISUAL_PROVIDER` in `.env`).

Usage:
    $env:VISUAL_PROVIDER="pexels"; $env:PEXELS_API_KEY="..."; uv run python scripts/demo_render_short.py
    uv run --active python scripts/demo_render_short.py --visuals local_footage \
        --visual-local-dir ./my_clips
"""

from __future__ import annotations

import argparse
import uuid
from collections.abc import Sequence
from pathlib import Path

from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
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
from media_platform.production import MediaProductionPipeline


def _build_sample_package() -> ProductionPackageV1:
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
            voice_id="kokoro_af_heart",
            bgm_mood="dark_tension",
            target_lufs=-14.0,
            subtitle_margin_v=440,
        ),
        publish_metadata=PublishMetadata(
            title="The 13th Voicemail - Ep 1: The Cellar Line",
            description="Serialized psychological thriller Short with real scene footage.",
            tags=("thriller", "shorts", "mystery"),
            contains_synthetic_media=True,
        ),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local deterministic MP4 render CLI requiring real scene-specific footage."
    )
    parser.add_argument(
        "--visuals",
        choices=("pexels", "veo", "fal", "local_footage"),
        default="",
        help="Real visual provider (or set VISUAL_PROVIDER env var; synthetic is forbidden).",
    )
    parser.add_argument("--visual-model", default="", help="Optional model ID for veo/fal.")
    parser.add_argument("--visual-local-dir", default="", help="Local directory for local_footage.")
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
    visuals = build_visual_adapter(
        provider=str(args.visuals) if args.visuals else None,
        settings=visual_cfg,
        app_env="production",
        allow_synthetic=False,
    )

    work_dir = Path(args.out_dir).resolve()
    store_dir = work_dir / "local_object_store"
    storage = LocalObjectStorageAdapter(root_dir=store_dir, bucket="local-demo")
    storage.ensure_bucket()

    pipeline = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=visuals,
        bgm=SyntheticBGMAdapter(),
        storage=storage,
        allow_placeholder_visuals=False,
        require_video_visuals=True,
        platform_git_sha="real-visual-demo",
    )

    package = _build_sample_package()
    run_id = uuid.uuid4()
    result = pipeline.produce_package(
        package=package,
        production_run_id=run_id,
        work_dir=work_dir / f"run_{run_id.hex[:8]}",
        prefer_qsv=not args.no_qsv,
    )

    qa = result.qa_report
    print("\n=== Deterministic Media Production Demo (Real Footage Verified) ===\n")
    print(f"Final MP4       : {result.final_video_path}")
    print(f"Contact Sheet   : {result.contact_sheet_path}")
    print(f"Video Encoder   : {result.render_result.video_encoder}")
    print(f"Resolution/FPS  : {qa.width}x{qa.height} @ {qa.fps:.2f} fps")
    print(f"Duration (V/A)  : {qa.video_duration_sec:.3f}s / {qa.audio_duration_sec:.3f}s")
    print(f"A/V Sync Delta  : {qa.av_sync_delta_ms:.2f} ms (limit < 100.0 ms)")
    print(f"Integrated LUFS : {qa.integrated_lufs} LUFS (target -14.0 LUFS)")
    print(f"QA Passed       : {qa.passed}")
    print(f"Visual Validated: {result.visual_validation.passed if result.visual_validation else False}")
    for vis in result.scene_visual_results:
        print(
            f"  Scene {vis.scene_index}: provider={vis.source_provider} "
            f"asset={vis.provider_asset_id} {vis.width}x{vis.height} "
            f"({vis.duration_sec}s) -> {vis.asset_path}"
        )
    print(f"Video SHA-256   : {result.final_video_ref.sha256_hash}")
    print(f"Manifest SHA-256: {result.manifest_sha256}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
