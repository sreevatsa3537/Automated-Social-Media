"""Unit tests for Phase 4B hardware capability prober and worker admission guards."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from media_platform.worker import (
    PROBE_VERSION,
    parse_ffmpeg_encoder_names,
    parse_ffmpeg_filter_names,
    probe_worker_hardware,
)


def test_parse_ffmpeg_filter_and_encoder_names_handle_ffmpeg_5_6_7_and_ignore_descriptions() -> None:
    filters_out = (
        "  T. = Timeline support\n"
        "  .S = Slice threading\n"
        " ... zoompan           V->V       Apply Zoom & Pan.\n"
        " T.. sidechaincompress AA->A      Sidechain compressor.\n"
        " ..  xfade             VV->V      Cross fade (FFmpeg 6/7 2-char flags).\n"
        " T.  loudnorm          A->A       Loudnorm (FFmpeg 6/7 2-char flags).\n"
        " ... otherfilter       V->V       mentions ass and blackdetect in description\n"
    )
    encoders_out = (
        " V..... = Video\n"
        " V....D libx264              H.264 / AVC\n"
        " V..... fake_enc             mentions h264_qsv in description\n"
    )
    filters = parse_ffmpeg_filter_names(filters_out)
    encoders = parse_ffmpeg_encoder_names(encoders_out)

    assert filters == {"zoompan", "sidechaincompress", "xfade", "loudnorm", "otherfilter"}
    assert "ass" not in filters
    assert "blackdetect" not in filters
    assert encoders == {"libx264", "fake_enc"}
    assert "h264_qsv" not in encoders


def test_probe_worker_hardware_detects_cpu_qsv_and_piper_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_which(binary: str) -> str | None:
        return f"/usr/bin/{binary}" if binary in {"ffmpeg", "ffprobe", "piper"} else None

    fake_filters = (
        " ..  zoompan           V->V       Zoom.\n"
        " ..  xfade             VV->V      Xfade.\n"
        " T.  sidechaincompress AA->A      Sidechain.\n"
        " ..  loudnorm          A->A       Loudnorm.\n"
        " ..  ass               V->V       ASS.\n"
        " ..  blackdetect       V->V       Black.\n"
        " ..  silencedetect     A->A       Silence.\n"
    )
    fake_encoders = (
        " V....D libx264              H.264 / AVC\n"
        " V..... h264_qsv             Intel QSV H.264\n"
    )

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("shell") is False
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 7.1-probe\n", stderr="")
        if "-filters" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=fake_filters, stderr="")
        if "-encoders" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=fake_encoders, stderr="")
        if "h264_qsv" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

    monkeypatch.setattr(shutil, "which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    probe = probe_worker_hardware(scratch_dir=tmp_path, test_qsv_live=True)
    assert probe.probe_version == PROBE_VERSION
    assert probe.ffmpeg_available is True
    assert probe.ffprobe_available is True
    assert probe.qsv_live_ok is True
    assert "ffmpeg_cpu" in probe.declared_capabilities
    assert "ffmpeg_qsv" in probe.declared_capabilities
    assert "piper_tts" in probe.declared_capabilities
    assert probe.free_disk_gb >= 0.0
    assert probe.hardware_specs["missing_ffmpeg_filters"] == []
