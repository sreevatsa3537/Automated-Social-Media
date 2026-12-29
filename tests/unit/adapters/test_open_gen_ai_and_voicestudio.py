"""Unit tests for Open-Generative-AI adapters, VoiceStudio TTS, and Admin ProviderPolicy."""

from __future__ import annotations

import array
import io
import subprocess
import wave
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

import media_platform.adapters.media.open_gen_ai as oga_mod
from media_platform.adapters.media import (
    HybridKeyframeVideoAdapter,
    MuApiVisualAdapter,
    StableDiffusionCppAdapter,
    VoiceStudioTTSAdapter,
    Wan2GPAdapter,
    build_visual_adapter,
)
from media_platform.control.provider_policy import (
    ProviderPolicy,
    enforce_provider_allowed,
)
from media_platform.core.errors import (
    BudgetEnforcementError,
    SecurityViolationError,
    ValidationGateError,
)
from media_platform.core.visual_config import VisualProviderSettings


def _make_wav_bytes(*, sample_rate_hz: int = 48_000, frames: int = 24_000) -> bytes:
    buf = io.BytesIO()
    samples = array.array("h", [1500] * frames)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def test_sd_cpp_adapter_discovers_local_ai_dir_hashes_model_and_uses_shell_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_dir = tmp_path / "local-ai"
    (local_dir / "bin").mkdir(parents=True)
    (local_dir / "models").mkdir(parents=True)
    fake_bin = local_dir / "bin" / "sd-cli"
    fake_bin.write_bytes(b"#!/bin/sh\n")
    fake_model = local_dir / "models" / "z_image_turbo.gguf"
    fake_model.write_bytes(b"fake-gguf-weights")

    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("shell") is False
        seen_cmds.append(cmd)
        out_path = Path(cmd[cmd.index("-o") + 1])
        out_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"p" * 512)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(
        oga_mod,
        "_probe_media_stream",
        lambda _p, **_kw: (576, 1024, None, None),
    )

    adapter = StableDiffusionCppAdapter(local_ai_dir=local_dir, steps=8)
    setup = adapter.validate_setup()
    assert len(setup["model_sha256"]) == 64

    res = adapter.generate_scene_visual(
        scene_index=0,
        visual_prompt="Bedroom nightstand glowing 2:14 AM digital clock",
        narration_text="At two fourteen AM, the phone rang.",
        width=1080,
        height=1920,
        output_path=tmp_path / "scene_00.png",
    )
    assert res.media_type == "image"
    assert res.is_placeholder is False
    assert res.source_provider == "open_gen_ai_sd_cpp"
    assert res.model_version.startswith("sdcpp+")
    assert "--steps" in seen_cmds[0]
    assert "8" in seen_cmds[0]


def test_muapi_visual_adapter_enforces_paid_gate_uploads_start_frame_and_polls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        oga_mod,
        "_probe_media_stream",
        lambda _p, **_kw: (1080, 1920, 5.0, 24.0),
    )

    with pytest.raises(BudgetEnforcementError, match="ALLOW_PAID_INFERENCE=true"):
        MuApiVisualAdapter(api_key=SecretStr("mu-secret"), allow_paid_inference=False)

    uploaded_count = 0
    seen_endpoints: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal uploaded_count
        if req.url.host == "api.muapi.ai":
            assert req.headers.get("x-api-key") == "mu-secret-key"
            assert "mu-secret-key" not in str(req.url)
            if req.url.path == "/api/v1/upload_file":
                uploaded_count += 1
                return httpx.Response(200, json={"url": "https://cdn.muapi.test/frame0.png"})
            if req.method == "POST" and req.url.path.startswith("/api/v1/"):
                seen_endpoints.append(req.url.path)
                return httpx.Response(200, json={"request_id": "mu-req-42"})
            if req.url.path == "/api/v1/predictions/mu-req-42/result":
                return httpx.Response(
                    200,
                    json={
                        "status": "completed",
                        "outputs": ["https://cdn.muapi.test/video_42.mp4"],
                    },
                )
        if req.url.host == "cdn.muapi.test":
            return httpx.Response(200, content=b"\x00\x00\x00\x20ftypmp42" + b"m" * 2048)
        return httpx.Response(404)

    muapi = MuApiVisualAdapter(
        api_key=SecretStr("mu-secret-key"),
        allow_paid_inference=True,
        poll_interval_sec=0.01,
        transport=httpx.MockTransport(_handler),
    )
    frame_file = tmp_path / "kf0.png"
    frame_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"k" * 256)

    i2v_res = muapi.animate_keyframe(
        scene_index=0,
        start_frame_path=frame_file,
        visual_prompt="Macro brass filings glittering under flashlight",
        narration_text="Fresh brass filings glittered.",
        width=1080,
        height=1920,
        output_path=tmp_path / "out_i2v.mp4",
    )
    assert uploaded_count == 1
    assert seen_endpoints == ["/api/v1/kling-v2.1-i2v"]
    assert i2v_res.media_type == "video"
    assert i2v_res.source_provider == "open_gen_ai_muapi"
    assert i2v_res.provider_asset_id == "muapi:mu-req-42"


def test_wangp_mcp_and_hybrid_keyframe_video_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_probe(path: Path, *, expect_video: bool = True, **_kw: Any) -> tuple[Any, ...]:
        if expect_video:
            return (720, 1280, 4.5, 24.0)
        return (576, 1024, None, None)

    monkeypatch.setattr(oga_mod, "_probe_media_stream", _fake_probe)

    def _mcp_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "gpu-box.local":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": "1", "result": {"video_url": "https://gpu-cdn.test/a.mp4"}},
            )
        if req.url.host == "gpu-cdn.test":
            return httpx.Response(200, content=b"\x00\x00\x00\x20ftypmp42" + b"w" * 2048)
        return httpx.Response(404)

    wangp = Wan2GPAdapter(
        mcp_url="http://gpu-box.local:7866/mcp",
        transport=httpx.MockTransport(_mcp_handler),
    )

    # Mock keyframe adapter using sd_cpp
    local_dir = tmp_path / "local-ai"
    (local_dir / "bin").mkdir(parents=True)
    (local_dir / "models").mkdir(parents=True)
    (local_dir / "bin" / "sd-cli").write_bytes(b"bin")
    (local_dir / "models" / "flux.gguf").write_bytes(b"weights")

    def _fake_sd_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        out_path = Path(cmd[cmd.index("-o") + 1])
        out_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"q" * 512)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_sd_run)
    kf_adapter = StableDiffusionCppAdapter(local_ai_dir=local_dir)

    hybrid = HybridKeyframeVideoAdapter(
        keyframe_adapter=kf_adapter,
        video_adapter=wangp,
        hero_scene_indices=(0,),
    )
    # Scene 0 is a hero scene -> animated to video via Wan2GP
    s0 = hybrid.generate_scene_visual(
        scene_index=0,
        visual_prompt="Dark 2:14 AM bedroom clock",
        width=1080,
        height=1920,
        output_path=tmp_path / "s0.png",
    )
    assert s0.media_type == "video"
    assert s0.source_provider == "open_gen_ai_wan2gp"
    assert s0.provider_metadata["keyframe_provider"] == "open_gen_ai_sd_cpp"

    # Scene 1 is non-hero -> stays verified local AI keyframe image ($0.00)
    s1 = hybrid.generate_scene_visual(
        scene_index=1,
        visual_prompt="Macro brass filings beside deadbolt",
        width=1080,
        height=1920,
        output_path=tmp_path / "s1.png",
    )
    assert s1.media_type == "image"
    assert s1.source_provider == "open_gen_ai_sd_cpp"


def test_voicestudio_tts_adapter_writes_verified_48khz_wav(tmp_path: Path) -> None:
    wav_48k = _make_wav_bytes(sample_rate_hz=48_000, frames=24_000)

    def _handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/v1/audio/speech"
        return httpx.Response(200, content=wav_48k)

    tts = VoiceStudioTTSAdapter(
        base_url="http://127.0.0.1:3900",
        model="omnivoice",
        transport=httpx.MockTransport(_handler),
    )
    out = tmp_path / "vs.wav"
    res = tts.synthesize(
        text="Then the cellar latch clicked open.",
        voice_id="thriller_narrator",
        output_path=out,
    )
    assert res.audio_path == out
    assert res.sample_rate_hz == 48_000
    assert res.duration_sec == pytest.approx(0.5)
    assert res.source_provider == "local_voicestudio_tts"
    assert len(res.sha256_hash) == 64


def test_admin_provider_policy_blocks_synthetic_unapproved_and_unpaid_providers() -> None:
    # Synthetic is permanently forbidden in Admin ProviderPolicy
    with pytest.raises(SecurityViolationError, match="Forbidden placeholder/mock provider"):
        ProviderPolicy(allowed_visual_providers=("synthetic",))  # type: ignore[arg-type]

    # Option 1: AI-first hybrid policy (disallows Pexels)
    ai_policy = ProviderPolicy(
        visual_mode="HYBRID_KEYFRAME_I2V",
        allowed_visual_providers=("sd_cpp", "muapi", "hybrid"),
        primary_keyframe_provider="sd_cpp",
        primary_video_provider="muapi",
        hero_scene_indices=(0, -1),
        allowed_tts_providers=("voicestudio", "kokoro"),
        primary_tts_provider="voicestudio",
        allow_paid_visuals=True,
    )
    assert ai_policy.resolved_hero_scenes(3) == {0, 2}
    enforce_provider_allowed(ai_policy, capability="visual", provider="sd_cpp")
    enforce_provider_allowed(
        ai_policy, capability="visual", provider="muapi", allow_paid_inference=True
    )
    # Paid provider still blocked if global ALLOW_PAID_INFERENCE=false
    with pytest.raises(SecurityViolationError, match="ALLOW_PAID_INFERENCE=true"):
        enforce_provider_allowed(
            ai_policy, capability="visual", provider="muapi", allow_paid_inference=False
        )
    # Pexels blocked when Admin allowlist excludes it
    with pytest.raises(SecurityViolationError, match="blocked by Admin ProviderPolicy"):
        enforce_provider_allowed(ai_policy, capability="visual", provider="pexels")
    # Piper blocked when Admin allowlist only allows voicestudio + kokoro
    with pytest.raises(SecurityViolationError, match="blocked by Admin ProviderPolicy"):
        enforce_provider_allowed(ai_policy, capability="tts", provider="piper")

    # Factory also enforces allowed_providers fail-closed
    cfg = VisualProviderSettings(
        _env_file=None,  # type: ignore[call-arg]
        pexels_api_key=SecretStr("pk-test"),
    )
    with pytest.raises(SecurityViolationError, match="blocked by Admin ProviderPolicy"):
        build_visual_adapter(
            provider="pexels",
            settings=cfg,
            app_env="production",
            allowed_providers=ai_policy.allowed_visual_providers,
        )

    # Option 2: Retained stock/local policy explicitly allows pexels
    opt2_policy = ProviderPolicy(
        visual_mode="STOCK_OR_LOCAL_VIDEO",
        allowed_visual_providers=("pexels", "local_footage"),
        primary_video_provider="pexels",
    )
    enforce_provider_allowed(opt2_policy, capability="visual", provider="pexels")
    assert opt2_policy.requires_video_footage() is True

    # Invalid consistency rejected
    with pytest.raises(ValueError, match="primary_video_provider"):
        ProviderPolicy(
            visual_mode="FULL_AI_VIDEO",
            allowed_visual_providers=("sd_cpp",),
            primary_video_provider="muapi",
        )

    # Invalid base URL rejected for VoiceStudio
    with pytest.raises(ValidationGateError, match="http/https"):
        VoiceStudioTTSAdapter(base_url="ftp://bad")
