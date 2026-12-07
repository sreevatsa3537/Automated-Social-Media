"""Unit tests for Phase 0 host verification script parsing helpers."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "verify_host_env.py"


def _load_audit_module() -> Any:
    spec = importlib.util.spec_from_file_location("verify_host_env", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parse_ffmpeg_capabilities_detects_required_filters_and_qsv() -> None:
    mod = _load_audit_module()
    fake_encoders = " V..... libx264              H.264 / AVC\n V..... h264_qsv             Intel QSV H.264\n"
    fake_filters = (
        " ... zoompan           V->V       Apply Zoom & Pan effect.\n"
        " ... xfade             VV->V      Cross fade one video with another.\n"
        " T.. sidechaincompress AA->A      Sidechain compressor.\n"
        " ... loudnorm          A->A       EBU R128 loudness normalization\n"
        " ... ass               V->V       Render ASS subtitles.\n"
        " ... blackdetect       V->V       Detect video intervals that are black.\n"
        " ... silencedetect     A->A       Detect silence.\n"
    )
    parsed = mod.parse_ffmpeg_capabilities(fake_encoders, fake_filters)
    assert parsed["encoders"]["libx264"] is True
    assert parsed["encoders"]["h264_qsv"] is True
    assert parsed["encoders"]["h264_nvenc"] is False
    assert all(parsed["filters"].values())


def test_parse_ffmpeg_capabilities_ignores_description_false_positives() -> None:
    mod = _load_audit_module()
    tricky_encoders = " V..... fake_enc             mentions h264_qsv and libx264 in description\n"
    tricky_filters = " ... otherfilter       V->V       mentions zoompan and xfade and ass in text\n"
    parsed = mod.parse_ffmpeg_capabilities(tricky_encoders, tricky_filters)
    assert parsed["encoders"]["h264_qsv"] is False
    assert parsed["encoders"]["libx264"] is False
    assert parsed["filters"]["zoompan"] is False
    assert parsed["filters"]["xfade"] is False
    assert parsed["filters"]["ass"] is False
