"""Phase 4B single-laptop media render worker CLI entrypoint.

Visual production policy:
- Production worker ALWAYS uses a real visual provider (`pexels`, `veo`, `fal`, or `local_footage`)
  resolved from `--visuals` / `VISUAL_PROVIDER` and enforces `allow_placeholder_visuals=False` +
  `require_video_visuals=True`.
- Synthetic geometric placeholders are NEVER selected or silently fallen back to by this CLI.

Capability trust model:
- Local auto-registration ALWAYS registers with empty verified `capabilities=[]` and reports
  probed capabilities strictly as `declared_capabilities` via worker heartbeat.
- To opt into promoting local probe capabilities during single-laptop development, pass
  `--trust-local-probe` explicitly (strictly forbidden outside `APP_ENV=development`).
- Supplying only one of `--worker-id` or `--worker-token` fails closed rather than silently
  registering a duplicate worker.

Usage:
    uv run --active python scripts/run_media_worker.py --once --visuals pexels --trust-local-probe
    uv run --active python scripts/run_media_worker.py --worker-id <UUID> --worker-token <TOKEN> \
        --visuals veo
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
    build_visual_adapter,
)
from media_platform.control.workers import WorkerRegistryService
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.core.visual_config import VisualProviderSettings
from media_platform.ports.media import ForcedAlignmentPort, TTSProviderPort, VisualGeneratorPort
from media_platform.production import MediaProductionPipeline
from media_platform.runtime import PlatformContainer
from media_platform.worker import MediaRenderWorker, WorkerHardwareProbe, probe_worker_hardware

logger = get_logger(__name__)


def validate_worker_cli_credentials(
    *,
    worker_id_raw: str,
    worker_token_raw: str,
) -> tuple[uuid.UUID, SecretStr] | None:
    """Ensure `--worker-id` and `--worker-token` are provided together or both omitted."""
    wid = worker_id_raw.strip()
    tok = worker_token_raw.strip()
    if bool(wid) != bool(tok):
        msg = (
            "Both --worker-id (or WORKER_ID) and --worker-token (or WORKER_TOKEN) must be "
            "provided together; refusing to silently register a duplicate worker."
        )
        raise ValidationGateError(msg)
    if not wid:
        return None
    try:
        parsed_id = uuid.UUID(wid)
    except ValueError as exc:
        msg = f"Invalid --worker-id UUID: '{wid}'."
        raise ValidationGateError(msg) from exc
    return parsed_id, SecretStr(tok)


def register_or_resolve_local_worker(
    *,
    worker_registry: WorkerRegistryService,
    probe: WorkerHardwareProbe,
    app_env: str,
    worker_id_raw: str = "",
    worker_token_raw: str = "",
    trust_local_probe: bool = False,
) -> tuple[uuid.UUID, SecretStr, bool]:
    """Resolve existing credentials or register a new unverified worker (opt-in local trust)."""
    if trust_local_probe and app_env != "development":
        msg = f"--trust-local-probe is strictly forbidden in APP_ENV={app_env}."
        raise SecurityViolationError(msg)

    existing = validate_worker_cli_credentials(
        worker_id_raw=worker_id_raw,
        worker_token_raw=worker_token_raw,
    )
    if existing is not None:
        wid, tok = existing
        return wid, tok, False

    reg = worker_registry.register_worker(
        hostname=probe.hostname,
        os_platform=probe.os_platform,
        app_version="0.1.0",
        capabilities=[],
        hardware_specs=probe.hardware_specs,
        actor="local-cli",
    )
    wid = reg.worker.worker_id

    if trust_local_probe and probe.declared_capabilities:
        logger.warning(
            "local_dev_trust_probe_promoting_capabilities",
            worker_id=str(wid),
            capabilities=list(probe.declared_capabilities),
        )
        worker_registry.update_capabilities(
            worker_id=wid,
            capabilities=probe.declared_capabilities,
            actor="local-dev-bootstrap",
        )
    return wid, reg.bearer_token, True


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
        return FasterWhisperAlignmentAdapter(
            model_size=str(args.whisper_model),
            fallback_on_mismatch=bool(args.whisper_allow_fallback),
        )
    return ProportionalAlignmentAdapter()


def _build_production_visual_adapter(
    args: argparse.Namespace,
    *,
    app_env: str,
    allow_paid_inference: bool,
) -> VisualGeneratorPort:
    base_cfg = VisualProviderSettings()
    overrides: dict[str, object] = {"allow_paid_inference": allow_paid_inference}
    if args.visual_model:
        overrides["visual_model"] = str(args.visual_model)
    if args.visual_local_dir:
        overrides["visual_local_dir"] = Path(args.visual_local_dir)
    visual_cfg = base_cfg.model_copy(update=overrides)
    return build_visual_adapter(
        provider=str(args.visuals) if args.visuals else None,
        settings=visual_cfg,
        app_env=app_env,
        allow_synthetic=False,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run local Phase 4B MediaRenderWorker.")
    parser.add_argument("--worker-id", default=os.environ.get("WORKER_ID", ""))
    parser.add_argument("--worker-token", default=os.environ.get("WORKER_TOKEN", ""))
    parser.add_argument(
        "--trust-local-probe",
        action="store_true",
        help=(
            "Development-only opt-in: explicitly promote local hardware probe capabilities "
            "into verified scheduling capabilities on registration."
        ),
    )
    parser.add_argument("--once", action="store_true", help="Process at most one job then exit.")
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--lease-seconds", type=int, default=180)
    parser.add_argument("--min-free-disk-gb", type=float, default=2.0)
    parser.add_argument("--no-qsv", action="store_true", help="Force libx264 instead of h264_qsv.")
    parser.add_argument(
        "--visuals",
        choices=("pexels", "veo", "fal", "local_footage"),
        default="",
        help="Real visual footage provider (or set VISUAL_PROVIDER env var; never synthetic).",
    )
    parser.add_argument("--visual-model", default="", help="Optional model ID for veo/fal.")
    parser.add_argument("--visual-local-dir", default="", help="Directory for local_footage.")
    parser.add_argument("--tts", choices=("synthetic", "piper", "kokoro"), default="synthetic")
    parser.add_argument("--piper-model", default="")
    parser.add_argument("--kokoro-model", default="")
    parser.add_argument("--kokoro-voices", default="")
    parser.add_argument("--aligner", choices=("proportional", "whisper"), default="proportional")
    parser.add_argument("--whisper-model", default="base.en")
    parser.add_argument(
        "--whisper-allow-fallback",
        action="store_true",
        help="Allow explicit proportional alignment fallback if Whisper ASR mismatches transcript.",
    )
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

        visual_adapter = _build_production_visual_adapter(
            args,
            app_env=container.settings.app_env,
            allow_paid_inference=container.settings.allow_paid_inference,
        )

        worker_id, bearer_token, newly_registered = register_or_resolve_local_worker(
            worker_registry=container.worker_registry,
            probe=probe,
            app_env=container.settings.app_env,
            worker_id_raw=str(args.worker_id),
            worker_token_raw=str(args.worker_token),
            trust_local_probe=bool(args.trust_local_probe),
        )
        if newly_registered:
            mode = (
                f"promoted={probe.declared_capabilities}"
                if args.trust_local_probe
                else "verified=[] (awaiting operator capability promotion)"
            )
            print(f"Registered local worker: {worker_id} ({mode})")

        pipeline = MediaProductionPipeline(
            tts=_build_tts_adapter(args),
            aligner=_build_alignment_adapter(args),
            visuals=visual_adapter,
            bgm=SyntheticBGMAdapter(),
            storage=container.storage,
            allow_placeholder_visuals=False,
            require_video_visuals=True,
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
            summary = worker.run_forever(
                stop_event=stop_event,
                poll_interval_seconds=args.poll_interval,
            )
            print(
                f"Worker drained cleanly: processed={summary.total_processed}, "
                f"succeeded={summary.succeeded_count}, cancelled={summary.cancelled_count}, "
                f"dead_letter={summary.dead_letter_count}."
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
