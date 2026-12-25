"""Phase 4B single-laptop media render worker CLI entrypoint.

Usage:
    uv run --active python scripts/run_media_worker.py --once --tts synthetic --aligner proportional
    uv run --active python scripts/run_media_worker.py --worker-id <UUID> --worker-token <TOKEN>
"""

from __future__ import annotations

import argparse
import os
import signal
import threading
import uuid
from collections.abc import Sequence
from pathlib import Path

from pydantic import SecretStr

from media_platform.adapters.media import (
    FasterWhisperAlignmentAdapter,
    KokoroOnnxTTSAdapter,
    PiperTTSAdapter,
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)
from media_platform.ports.media import ForcedAlignmentPort, TTSProviderPort
from media_platform.production import MediaProductionPipeline
from media_platform.runtime import PlatformContainer
from media_platform.worker import MediaRenderWorker, probe_worker_hardware


def _build_tts_adapter(args: argparse.Namespace) -> TTSProviderPort:
    if args.tts == "piper":
        if not args.piper_model:
            msg = "--piper-model is required when --tts=piper."
            raise SystemExit(msg)
        return PiperTTSAdapter(model_path=Path(args.piper_model))
    if args.tts == "kokoro":
        if not args.kokoro_model or not args.kokoro_voices:
            msg = "--kokoro-model and --kokoro-voices are required when --tts=kokoro."
            raise SystemExit(msg)
        return KokoroOnnxTTSAdapter(
            model_path=Path(args.kokoro_model),
            voices_path=Path(args.kokoro_voices),
        )
    return SyntheticTTSAdapter()


def _build_alignment_adapter(args: argparse.Namespace) -> ForcedAlignmentPort:
    if args.aligner == "whisper":
        return FasterWhisperAlignmentAdapter(model_size=str(args.whisper_model))
    return ProportionalAlignmentAdapter()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run local Phase 4B MediaRenderWorker.")
    parser.add_argument("--worker-id", default=os.environ.get("WORKER_ID", ""))
    parser.add_argument("--worker-token", default=os.environ.get("WORKER_TOKEN", ""))
    parser.add_argument("--once", action="store_true", help="Process at most one job then exit.")
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--lease-seconds", type=int, default=180)
    parser.add_argument("--min-free-disk-gb", type=float, default=2.0)
    parser.add_argument("--no-qsv", action="store_true", help="Force libx264 instead of h264_qsv.")
    parser.add_argument("--tts", choices=("synthetic", "piper", "kokoro"), default="synthetic")
    parser.add_argument("--piper-model", default="")
    parser.add_argument("--kokoro-model", default="")
    parser.add_argument("--kokoro-voices", default="")
    parser.add_argument("--aligner", choices=("proportional", "whisper"), default="proportional")
    parser.add_argument("--whisper-model", default="base.en")
    args = parser.parse_args(list(argv) if argv is not None else None)

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    with PlatformContainer.from_settings(configure_structlog=True) as container:
        container.storage.ensure_bucket()
        scratch_dir = container.settings.scratch_dir.resolve()
        probe = probe_worker_hardware(scratch_dir=scratch_dir, test_qsv_live=not args.no_qsv)

        if args.worker_id and args.worker_token:
            worker_id = uuid.UUID(args.worker_id)
            bearer_token = SecretStr(args.worker_token)
        else:
            reg = container.worker_registry.register_worker(
                hostname=probe.hostname,
                os_platform=probe.os_platform,
                app_version="0.1.0",
                capabilities=probe.declared_capabilities,
                hardware_specs=probe.hardware_specs,
                actor="local-cli",
            )
            worker_id = reg.worker.worker_id
            bearer_token = reg.bearer_token
            print(f"Registered local worker: {worker_id} (caps={probe.declared_capabilities})")

        pipeline = MediaProductionPipeline(
            tts=_build_tts_adapter(args),
            aligner=_build_alignment_adapter(args),
            visuals=SyntheticVisualAdapter(),
            bgm=SyntheticBGMAdapter(),
            storage=container.storage,
        )
        worker = MediaRenderWorker(
            worker_id=worker_id,
            bearer_token=bearer_token,
            session_factory=container.session_factory,
            job_queue=container.job_queue,
            worker_registry=container.worker_registry,
            run_lifecycle=container.run_lifecycle,
            pipeline=pipeline,
            scratch_dir=scratch_dir,
            lease_seconds=args.lease_seconds,
            min_free_disk_gb=args.min_free_disk_gb,
            prefer_qsv=not args.no_qsv,
        )
        worker.report_hardware_probe(revive_offline=True)

        if args.once:
            outcome = worker.run_once()
            print(f"Worker run_once result: {outcome.outcome if outcome else 'IDLE'}")
        else:
            outcomes = worker.run_forever(
                stop_event=stop_event,
                poll_interval_seconds=args.poll_interval,
            )
            print(f"Worker drained cleanly after {len(outcomes)} job(s).")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
