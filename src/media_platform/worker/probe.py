"""Phase 4B hardware capability prober (Stage 2 of the staged worker capability trust model).

Runs bounded `subprocess.run(..., shell=False, timeout=...)` checks to report probed host
capabilities as `declared_capabilities` + `probe_version` via worker heartbeats.
Control-Plane verified `worker.capabilities` remain the authoritative scheduling gate.
"""

from __future__ import annotations

import importlib.util
import os
import platform
import re
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

PROBE_VERSION = "probe-1.0"

REQUIRED_FFMPEG_FILTERS = (
    "zoompan",
    "xfade",
    "sidechaincompress",
    "loudnorm",
    "ass",
    "blackdetect",
    "silencedetect",
)

# FFmpeg 6/7 uses 2-char filter flags (`..`, `T.`, `.S`, `TS`), while FFmpeg 4/5 uses 3-char (`TSC`).
_FILTER_FLAGS_RE = re.compile(r"^[TSC.]{2,4}$")
_FILTER_IO_RE = re.compile(r"^[AVN|]+->[AVN|]+$")
_ENCODER_FLAGS_RE = re.compile(r"^[VAS][A-Z.]{4,7}$")


class WorkerHardwareProbe(BaseModel):
    """Structured local worker hardware and toolchain capability probe report."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    probe_version: str = PROBE_VERSION
    hostname: str = Field(min_length=1, max_length=128)
    os_platform: str = Field(min_length=1, max_length=64)
    declared_capabilities: tuple[str, ...]
    ffmpeg_available: bool
    ffprobe_available: bool
    qsv_live_ok: bool
    free_disk_gb: float = Field(ge=0.0)
    cpu_count: int = Field(ge=1)
    hardware_specs: dict[str, Any]


def _run_probe_cmd(args: list[str], *, timeout_sec: int = 15) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            shell=False,
            check=False,
        )
        return completed.returncode, completed.stdout, completed.stderr
    except FileNotFoundError:
        return 127, "", f"Executable not found: {args[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"Probe command timed out after {timeout_sec}s"


def parse_ffmpeg_filter_names(filters_output: str) -> set[str]:
    """Parse exact filter tokens from `ffmpeg -hide_banner -filters` across FFmpeg 4/5/6/7+."""
    found: set[str] = set()
    for line in filters_output.splitlines():
        parts = line.strip().split()
        if (
            len(parts) >= 3
            and _FILTER_FLAGS_RE.match(parts[0])
            and _FILTER_IO_RE.match(parts[2])
        ):
            found.add(parts[1].strip())
    return found


def parse_ffmpeg_encoder_names(encoders_output: str) -> set[str]:
    """Parse exact encoder tokens from `ffmpeg -hide_banner -encoders` across FFmpeg versions."""
    found: set[str] = set()
    for line in encoders_output.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and _ENCODER_FLAGS_RE.match(parts[0]) and parts[1] != "=":
            found.add(parts[1].strip())
    return found


def probe_worker_hardware(
    *,
    scratch_dir: Path,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    piper_bin: str = "piper",
    test_qsv_live: bool = True,
) -> WorkerHardwareProbe:
    """Inspect local FFmpeg/QSV/TTS/alignment/disk capabilities safely without shell calls."""
    scratch_dir.mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(scratch_dir.resolve())
    free_disk_gb = round(disk.free / float(1024**3), 2)
    cpu_count = max(1, os.cpu_count() or 1)

    ffmpeg_path = shutil.which(ffmpeg_bin)
    ffprobe_path = shutil.which(ffprobe_bin)
    piper_path = shutil.which(piper_bin)
    ffmpeg_available = ffmpeg_path is not None
    ffprobe_available = ffprobe_path is not None

    declared: set[str] = set()
    missing_filters: list[str] = list(REQUIRED_FFMPEG_FILTERS)
    qsv_live_ok = False
    ffmpeg_version = ""

    if ffmpeg_available and ffprobe_available:
        ver_code, ver_out, ver_err = _run_probe_cmd([ffmpeg_bin, "-version"], timeout_sec=10)
        if ver_code == 0:
            lines = (ver_out or ver_err).splitlines()
            ffmpeg_version = lines[0].strip()[:128] if lines else ""

        flt_code, flt_out, _ = _run_probe_cmd(
            [ffmpeg_bin, "-hide_banner", "-filters"], timeout_sec=15
        )
        enc_code, enc_out, _ = _run_probe_cmd(
            [ffmpeg_bin, "-hide_banner", "-encoders"], timeout_sec=15
        )
        filters = parse_ffmpeg_filter_names(flt_out) if flt_code == 0 else set()
        encoders = parse_ffmpeg_encoder_names(enc_out) if enc_code == 0 else set()
        missing_filters = [f for f in REQUIRED_FFMPEG_FILTERS if f not in filters]

        if not missing_filters and "libx264" in encoders:
            declared.add("ffmpeg_cpu")

        if not missing_filters and "h264_qsv" in encoders and test_qsv_live:
            qsv_code, _, _ = _run_probe_cmd(
                [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=duration=0.5:size=320x180:rate=30",
                    "-c:v",
                    "h264_qsv",
                    "-f",
                    "null",
                    "-",
                ],
                timeout_sec=20,
            )
            qsv_live_ok = qsv_code == 0
            if qsv_live_ok:
                declared.add("ffmpeg_qsv")

    if piper_path is not None:
        declared.add("piper_tts")
    if importlib.util.find_spec("kokoro_onnx") is not None:
        declared.add("kokoro_onnx")
    if importlib.util.find_spec("faster_whisper") is not None:
        declared.add("faster_whisper")

    hostname = (socket.gethostname().strip() or "local-worker")[:128]
    os_platform = f"{platform.system().lower()}-{platform.release()}"[:64]

    specs: dict[str, Any] = {
        "cpu_count_logical": cpu_count,
        "free_disk_gb": free_disk_gb,
        "ffmpeg_version": ffmpeg_version,
        "missing_ffmpeg_filters": missing_filters,
        "qsv_live_ok": qsv_live_ok,
        "piper_available": piper_path is not None,
        "kokoro_onnx_installed": "kokoro_onnx" in declared,
        "faster_whisper_installed": "faster_whisper" in declared,
    }

    return WorkerHardwareProbe(
        probe_version=PROBE_VERSION,
        hostname=hostname,
        os_platform=os_platform,
        declared_capabilities=tuple(sorted(declared)),
        ffmpeg_available=ffmpeg_available,
        ffprobe_available=ffprobe_available,
        qsv_live_ok=qsv_live_ok,
        free_disk_gb=free_disk_gb,
        cpu_count=cpu_count,
        hardware_specs=specs,
    )
