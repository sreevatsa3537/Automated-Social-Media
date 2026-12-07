"""Phase 0 non-destructive host environment and hardware capability audit.

Uses only the Python standard library so it can run before `uv sync`.
Writes a structured capability report to `<repo_root>/docs/audit/02_hardware_capabilities.json`.
Pass `--allow-no-docker` when developing with native PostgreSQL 16 + LocalObjectStorageAdapter.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MIN_PYTHON = (3, 12)
MIN_RAM_GB = 16.0
MIN_FREE_DISK_GB = 20.0

REQUIRED_FFMPEG_FILTERS = (
    "zoompan",
    "xfade",
    "sidechaincompress",
    "loudnorm",
    "ass",
    "blackdetect",
    "silencedetect",
)

CANDIDATE_VIDEO_ENCODERS = (
    "libx264",
    "h264_qsv",
    "hevc_qsv",
    "h264_nvenc",
    "h264_amf",
)

_ENCODER_LINE_RE = re.compile(r"^\s*[VAS\.]{6}\s+(\S+)\b")
_FILTER_LINE_RE = re.compile(r"^\s*[T\.][S\.][C\.]\s+(\S+)\s+\S+->\S+\b")


def run_cmd(args: list[str], timeout: int = 15) -> tuple[int, str, str]:
    """Execute a subprocess safely without shell interpolation."""
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
        return completed.returncode, completed.stdout.strip(), completed.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"Executable not found: {args[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout}s: {' '.join(args)}"


def get_memory_gb() -> dict[str, float | None]:
    """Return total and available RAM in GiB using OS-native stdlib APIs."""
    system = platform.system()
    if system == "Windows":

        class MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(MemoryStatusEx)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            gib = 1024**3
            return {
                "total_gib": round(status.ullTotalPhys / gib, 2),
                "available_gib": round(status.ullAvailPhys / gib, 2),
            }
        return {"total_gib": None, "available_gib": None}

    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        values: dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                key = parts[0].strip()
                val_parts = parts[1].strip().split()
                if val_parts and val_parts[0].isdigit():
                    values[key] = int(val_parts[0])
        gib_kb = 1024**2
        total = round(values["MemTotal"] / gib_kb, 2) if "MemTotal" in values else None
        avail = round(values["MemAvailable"] / gib_kb, 2) if "MemAvailable" in values else None
        return {"total_gib": total, "available_gib": avail}

    return {"total_gib": None, "available_gib": None}


def parse_ffmpeg_capabilities(encoders_output: str, filters_output: str) -> dict[str, dict[str, bool]]:
    """Parse `ffmpeg -encoders` and `-filters` line-by-line via strict column regexes."""
    found_encoders: set[str] = set()
    for line in encoders_output.splitlines():
        match = _ENCODER_LINE_RE.match(line)
        if match:
            found_encoders.add(match.group(1))

    found_filters: set[str] = set()
    for line in filters_output.splitlines():
        match = _FILTER_LINE_RE.match(line)
        if match:
            found_filters.add(match.group(1))

    encoders = {enc: enc in found_encoders for enc in CANDIDATE_VIDEO_ENCODERS}
    filters = {flt: flt in found_filters for flt in REQUIRED_FFMPEG_FILTERS}
    return {"encoders": encoders, "filters": filters}


def check_tool(binary: str, version_args: list[str]) -> dict[str, Any]:
    path = shutil.which(binary)
    if not path:
        return {"installed": False, "path": None, "version": None}
    code, out, err = run_cmd([binary, *version_args])
    first_line = (out or err).splitlines()[0] if (out or err) else ""
    return {
        "installed": code == 0,
        "path": path,
        "version": first_line,
    }


def check_docker() -> dict[str, Any]:
    cli = check_tool("docker", ["--version"])
    if not cli["installed"]:
        return {**cli, "daemon_running": False, "compose_version": None}

    info_code, _, info_err = run_cmd(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=10)
    comp_code, comp_out, _ = run_cmd(["docker", "compose", "version"], timeout=10)
    err_line = info_err.splitlines()[0] if info_err else "Unknown error"
    return {
        **cli,
        "daemon_running": info_code == 0,
        "daemon_error": None if info_code == 0 else err_line,
        "compose_version": comp_out.splitlines()[0] if comp_code == 0 and comp_out else None,
    }


def check_ffmpeg_capabilities() -> dict[str, Any]:
    ffmpeg_info = check_tool("ffmpeg", ["-version"])
    ffprobe_info = check_tool("ffprobe", ["-version"])
    result: dict[str, Any] = {
        "ffmpeg": ffmpeg_info,
        "ffprobe": ffprobe_info,
        "encoders": {},
        "filters": {},
        "qsv_live_test_passed": False,
    }
    if not ffmpeg_info["installed"]:
        return result

    enc_code, enc_out, _ = run_cmd(["ffmpeg", "-hide_banner", "-encoders"])
    flt_code, flt_out, _ = run_cmd(["ffmpeg", "-hide_banner", "-filters"])
    parsed = parse_ffmpeg_capabilities(
        enc_out if enc_code == 0 else "",
        flt_out if flt_code == 0 else "",
    )
    result["encoders"] = parsed["encoders"]
    result["filters"] = parsed["filters"]

    if result["encoders"].get("h264_qsv"):
        qsv_code, _, _ = run_cmd(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=duration=1:size=1080x1920:rate=30",
                "-c:v",
                "h264_qsv",
                "-f",
                "null",
                "-",
            ],
            timeout=20,
        )
        result["qsv_live_test_passed"] = qsv_code == 0

    return result


def check_git_state(repo_root: Path) -> dict[str, Any]:
    git_info = check_tool("git", ["--version"])
    if not git_info["installed"]:
        return {**git_info, "is_repo": False}

    inside_code, inside_out, _ = run_cmd(
        ["git", "-C", str(repo_root), "rev-parse", "--is-inside-work-tree"]
    )
    if inside_code != 0 or inside_out.lower() != "true":
        return {**git_info, "is_repo": False}

    _, branch, _ = run_cmd(["git", "-C", str(repo_root), "branch", "--show-current"])
    _, status_out, _ = run_cmd(["git", "-C", str(repo_root), "status", "--short"])
    _, log_out, _ = run_cmd(["git", "-C", str(repo_root), "log", "-n", "5", "--oneline"])

    return {
        **git_info,
        "is_repo": True,
        "branch": branch or "(detached/unborn)",
        "dirty_entries": status_out.splitlines() if status_out else [],
        "recent_commits": log_out.splitlines() if log_out else [],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Non-destructive Phase 0 host environment audit.")
    parser.add_argument(
        "--allow-no-docker",
        action="store_true",
        help="Downgrade missing/stopped Docker daemon to WARN (for native PostgreSQL 16 dev).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    repo_root = Path(__file__).resolve().parents[1]
    py_ver = (sys.version_info.major, sys.version_info.minor)
    disk = shutil.disk_usage(repo_root)
    free_disk_gib = round(disk.free / (1024**3), 2)
    mem = get_memory_gb()

    git_state = check_git_state(repo_root)
    uv_info = check_tool("uv", ["--version"])
    docker_info = check_docker()
    media_info = check_ffmpeg_capabilities()

    report: dict[str, Any] = {
        "audited_at_utc": datetime.now(UTC).isoformat(),
        "repo_root": str(repo_root),
        "host": {
            "os": platform.platform(),
            "machine": platform.machine(),
            "cpu_count_logical": os.cpu_count(),
            "memory": mem,
            "free_disk_gib": free_disk_gib,
        },
        "python": {
            "version": platform.python_version(),
            "executable": sys.executable,
            "meets_minimum": py_ver >= MIN_PYTHON,
        },
        "tools": {
            "git": git_state,
            "uv": uv_info,
            "docker": docker_info,
        },
        "media": media_info,
    }

    report_path = repo_root / "docs" / "audit" / "02_hardware_capabilities.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    failures: list[str] = []
    warnings: list[str] = []

    def log_check(status: str, label: str, detail: str) -> None:
        print(f"[{status:<4}] {label:<26} {detail}")

    print("\n=== Phase 0 Host Environment Audit ===\n")

    if py_ver >= MIN_PYTHON:
        log_check("PASS", "Python", f"{platform.python_version()} ({sys.executable})")
    else:
        msg = f"Found {platform.python_version()}, require >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}"
        log_check("FAIL", "Python", msg)
        failures.append(msg)

    total_ram = mem["total_gib"]
    if total_ram is not None and total_ram >= MIN_RAM_GB:
        log_check("PASS", "System RAM", f"{total_ram} GiB total ({mem['available_gib']} GiB available)")
    else:
        msg = f"Detected {total_ram} GiB RAM (recommended >= {MIN_RAM_GB} GiB)"
        log_check("WARN", "System RAM", msg)
        warnings.append(msg)

    if free_disk_gib >= MIN_FREE_DISK_GB:
        log_check("PASS", "Free Disk Space", f"{free_disk_gib} GiB free on {repo_root.drive or '/'}")
    else:
        msg = f"Only {free_disk_gib} GiB free (require >= {MIN_FREE_DISK_GB} GiB)"
        log_check("FAIL", "Free Disk Space", msg)
        failures.append(msg)

    if git_state["installed"]:
        if git_state.get("is_repo"):
            dirty = len(git_state.get("dirty_entries", []))
            repo_msg = f"branch={git_state.get('branch')} (dirty={dirty})"
        else:
            repo_msg = "NOT initialized (run `git init`)"
        log_check(
            "PASS" if git_state.get("is_repo") else "WARN",
            "Git",
            f"{git_state['version']} | {repo_msg}",
        )
    else:
        log_check("FAIL", "Git", "Not found on PATH")
        failures.append("Install Git: winget install Git.Git")

    if uv_info["installed"]:
        log_check("PASS", "uv Package Manager", uv_info["version"] or "installed")
    else:
        log_check("FAIL", "uv Package Manager", "Not found on PATH")
        failures.append(
            'Install uv: powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"'
        )

    if docker_info["installed"] and docker_info["daemon_running"]:
        log_check("PASS", "Docker & Compose", f"{docker_info['version']} | {docker_info['compose_version']}")
    else:
        detail = (
            f"CLI installed, daemon stopped ({docker_info.get('daemon_error')})"
            if docker_info["installed"]
            else "Not found on PATH"
        )
        if args.allow_no_docker:
            log_check("WARN", "Docker Daemon", f"{detail} (--allow-no-docker enabled)")
            warnings.append("Docker unavailable; use native PostgreSQL 16 + STORAGE_BACKEND=local.")
        else:
            log_check("FAIL", "Docker Daemon", detail)
            failures.append(
                "Start Docker Desktop (or re-run with --allow-no-docker for native PostgreSQL 16 dev)."
            )

    if media_info["ffmpeg"]["installed"] and media_info["ffprobe"]["installed"]:
        missing_filters = [f for f, ok in media_info["filters"].items() if not ok]
        qsv_status = "h264_qsv LIVE OK" if media_info["qsv_live_test_passed"] else "libx264 CPU fallback"
        if missing_filters:
            log_check("FAIL", "FFmpeg Filters", f"Missing required filters: {', '.join(missing_filters)}")
            failures.append(f"FFmpeg build missing filters: {', '.join(missing_filters)}")
        else:
            log_check("PASS", "FFmpeg & ffprobe", f"All 7 required filters present | Encoder: {qsv_status}")
    else:
        log_check("FAIL", "FFmpeg & ffprobe", "Not found on PATH")
        failures.append("Install full FFmpeg build: winget install Gyan.FFmpeg")

    print(f"\nReport written to: {report_path}")

    if warnings:
        print("\nWarnings:")
        for w in warnings:
            print(f"  - {w}")

    if failures:
        print("\nAction Required (Failures):")
        for f in failures:
            print(f"  - {f}")
        return 1

    print("\nResult: READY for Phase 1 foundation setup.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
