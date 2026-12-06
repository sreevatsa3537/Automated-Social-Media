"""Unit tests for Phase 0 host verification script parsing helpers."""

from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "verify_host_env.py"


def _load_audit_module():
    spec = importlib.util.spec_from_file_location("verify_host_env", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parse_ffmpeg_capabilities_detects_required_filters_and_qsv() -> None:
    mod = _load_audit_module()
    fake_encoders = " V..... libx264  H.264\n V..... h264_qsv  Intel QSV H.264\n"
    fake_filters = (
        " ... zoompan V->V\n"
        " ... xfade VV->V\n"
        " ... sidechaincompress AA->A\n"
        " ... loudnorm A->A\n"
        " ... ass V->V\n"
        " ... blackdetect V->V\n"
        " ... silencedetect A->A\n"
    )
    parsed = mod.parse_ffmpeg_capabilities(fake_encoders, fake_filters)
    assert parsed["encoders"]["libx264"] is True
    assert parsed["encoders"]["h264_qsv"] is True
    assert parsed["encoders"]["h264_nvenc"] is False
    assert all(parsed["filters"].values())
