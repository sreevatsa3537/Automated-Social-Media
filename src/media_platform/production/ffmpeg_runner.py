"""Safe FFmpeg/ffprobe subprocess wrapper with shell=False enforcement and QSV encoder probing.

Security invariants:
- `shell=False` is hardcoded and non-configurable (prevents shell injection; ruff S602/S605).
- Commands MUST be passed as non-empty `list[str]` with explicit positive `timeout_sec`.
- Hardware encoder probing (`h264_qsv`) runs a 1-second synthetic test encode and falls back
  cleanly to `libx264` if QSV hardware or drivers are unavailable.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import get_logger

logger = get_logger(__name__)

VideoEncoderName = Literal["h264_qsv", "libx264"]

DEFAULT_MEDIA_TIMEOUT_SEC = 180.0
DEFAULT_PROBE_TIMEOUT_SEC = 20.0


class CommandResult(BaseModel):
    """Structured result from a safe `subprocess.run(..., shell=False)` invocation."""

    model_config = ConfigDict(frozen=True)

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


class SubprocessRunner(Protocol):
    """Injectable safe command runner protocol for deterministic unit tests."""

    def run(
        self,
        args: Sequence[str],
        *,
        timeout_sec: float = DEFAULT_MEDIA_TIMEOUT_SEC,
        cwd: Path | None = None,
    ) -> CommandResult: ...


def _validate_command_args(args: Sequence[str], timeout_sec: float) -> list[str]:
    if not args:
        msg = "Subprocess command args must be non-empty."
        raise ValidationGateError(msg)
    if timeout_sec <= 0.0:
        msg = f"Subprocess timeout_sec must be > 0, got {timeout_sec}."
        raise ValueError(msg)
    validated: list[str] = []
    for item in args:
        if not isinstance(item, str) or "\x00" in item:
            msg = "Subprocess command arguments must be strings without NUL bytes."
            raise SecurityViolationError(msg)
        validated.append(item)
    return validated


class SafeSubprocessRunner:
    """Production command runner strictly enforcing `shell=False` and bounded timeouts."""

    def run(
        self,
        args: Sequence[str],
        *,
        timeout_sec: float = DEFAULT_MEDIA_TIMEOUT_SEC,
        cwd: Path | None = None,
    ) -> CommandResult:
        cmd = _validate_command_args(args, timeout_sec)
        try:
            completed = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                cwd=str(cwd) if cwd is not None else None,
                shell=False,
                check=False,
            )
        except FileNotFoundError as exc:
            msg = f"Required media executable not found on PATH: '{cmd[0]}'"
            raise ValidationGateError(msg, context={"executable": cmd[0]}) from exc
        except subprocess.TimeoutExpired as exc:
            msg = f"Media subprocess timed out after {timeout_sec}s: '{cmd[0]}'"
            raise ValidationGateError(
                msg,
                context={"executable": cmd[0], "timeout_sec": timeout_sec},
            ) from exc

        return CommandResult(
            args=tuple(cmd),
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


def is_ffmpeg_available(*, ffmpeg_bin: str = "ffmpeg", ffprobe_bin: str = "ffprobe") -> bool:
    """Return True if both `ffmpeg` and `ffprobe` executables are discoverable on PATH."""
    return shutil.which(ffmpeg_bin) is not None and shutil.which(ffprobe_bin) is not None


def detect_ffmpeg_version(
    runner: SubprocessRunner,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> str:
    """Read the first line of `ffmpeg -version` for `AssetManifestV1.render_spec` provenance."""
    res = runner.run([ffmpeg_bin, "-version"], timeout_sec=DEFAULT_PROBE_TIMEOUT_SEC)
    if res.returncode != 0:
        msg = f"Failed to inspect FFmpeg version (exit={res.returncode}): {res.stderr[:300]}"
        raise ValidationGateError(msg)
    first_line = (res.stdout or res.stderr).strip().splitlines()
    if not first_line:
        return "ffmpeg-unknown"
    return first_line[0][:128]


def select_video_encoder(
    runner: SubprocessRunner,
    *,
    prefer_qsv: bool = True,
    ffmpeg_bin: str = "ffmpeg",
) -> VideoEncoderName:
    """Select `h264_qsv` if a live 1-second hardware probe succeeds; otherwise fall back to `libx264`."""
    if prefer_qsv:
        probe_cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x222233:s=320x180:r=30:d=0.5",
            "-c:v",
            "h264_qsv",
            "-f",
            "null",
            "-",
        ]
        probe = runner.run(probe_cmd, timeout_sec=DEFAULT_PROBE_TIMEOUT_SEC)
        if probe.returncode == 0:
            logger.info("video_encoder_selected", encoder="h264_qsv", qsv_probe="passed")
            return "h264_qsv"
        logger.info("video_encoder_fallback", preferred="h264_qsv", selected="libx264")
    return "libx264"
