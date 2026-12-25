"""Zero-DB, $0.00 Phase 4A demo CLI rendering a real playable 9:16 MP4 Short locally.

Usage:
    uv run --active python scripts/demo_render_short.py
    uv run --active python scripts/demo_render_short.py --no-qsv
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
    SyntheticVisualAdapter,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts.production_package import (
    AudioMixDirective,
    ProductionPackageV1,
    PublishMetadata,
    SceneDirective,
)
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
                visual_prompt="Dim apartment hallway with a blinking red voicemail LED, noir lighting",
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
                visual_prompt="Macro flashlight beam over brass dust beside a steel deadbolt",
                camera_motion="pan_right",
                transition_in="fade",
                min_duration_sec=3.0,
            ),
            SceneDirective(
                scene_index=2,
                narration_text=(
                    "Then the cellar latch clicked open from the other side of the wall."
                ),
                visual_prompt="Iron basement door handle turning slowly in cold slate shadows",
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
            description="Serialized psychological thriller Short rendered via Phase 4A.",
            tags=("thriller", "shorts", "mystery"),
            contains_synthetic_media=True,
        ),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 4A local deterministic MP4 render demo.")
    parser.add_argument(
        "--out-dir",
        default="./scratch/demo_render",
        help="Scratch output directory for rendered MP4 and manifest.",
    )
    parser.add_argument(
        "--no-qsv",
        action="store_true",
        help="Skip Intel Quick Sync probe and encode directly with libx264.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    work_dir = Path(args.out_dir).resolve()
    store_dir = work_dir / "local_object_store"
    storage = LocalObjectStorageAdapter(root_dir=store_dir, bucket="local-demo")
    storage.ensure_bucket()

    pipeline = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=SyntheticVisualAdapter(),
        bgm=SyntheticBGMAdapter(),
        storage=storage,
        platform_git_sha="phase4a-demo",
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
    print("\n=== Phase 4A Deterministic Media Production Demo ($0.00 Spend) ===\n")
    print(f"Final MP4       : {result.final_video_path}")
    print(f"Video Encoder   : {result.render_result.video_encoder}")
    print(f"Resolution/FPS  : {qa.width}x{qa.height} @ {qa.fps:.2f} fps")
    print(f"Duration (V/A)  : {qa.video_duration_sec:.3f}s / {qa.audio_duration_sec:.3f}s")
    print(f"A/V Sync Delta  : {qa.av_sync_delta_ms:.2f} ms (limit < 100.0 ms)")
    print(f"Integrated LUFS : {qa.integrated_lufs} LUFS (target -14.0 LUFS)")
    print(f"QA Passed       : {qa.passed}")
    print(f"Video SHA-256   : {result.final_video_ref.sha256_hash}")
    print(f"Manifest SHA-256: {result.manifest_sha256}")
    print(f"Stored Inputs   : {len(result.manifest.inputs)} provenance artifacts\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
