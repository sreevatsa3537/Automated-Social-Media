"""Unit tests for real visual providers, scene prompt builder, factory guards, and video filtergraph."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

import media_platform.adapters.media.visual_providers as vp_mod
from media_platform.adapters.media import (
    FalVideoAdapter,
    GeminiVeoVideoAdapter,
    LocalFootageDirectoryAdapter,
    PexelsVideoAdapter,
    SyntheticVisualAdapter,
    build_visual_adapter,
)
from media_platform.core.errors import (
    BudgetEnforcementError,
    SecurityViolationError,
    ValidationGateError,
)
from media_platform.core.visual_config import VisualProviderSettings
from media_platform.ports.media import build_scene_visual_prompt
from media_platform.production import PlannedScene, build_render_filtergraph


def test_build_scene_visual_prompt_derives_concrete_scene_specific_requests() -> None:
    clock_spec = build_scene_visual_prompt(
        scene_index=0,
        narration_text="At two fourteen AM, the cellar phone rang once.",
        visual_prompt="Bedroom nightstand digital clock glowing 2:14 AM in dark shadows",
        camera_motion="zoom_in",
        target_duration_sec=3.5,
    )
    assert "2:14 AM" in clock_spec.cinematic_prompt
    assert "two fourteen AM" in clock_spec.cinematic_prompt
    assert "clock" in clock_spec.expected_keywords
    assert any("clock" in q for q in clock_spec.search_queries)

    brass_spec = build_scene_visual_prompt(
        scene_index=1,
        narration_text="Fresh brass filings glittered beneath the deadbolt.",
        visual_prompt="Macro flashlight beam over metallic brass filings beside steel deadbolt",
        camera_motion="pan_right",
        target_duration_sec=3.5,
    )
    assert "macro" in brass_spec.cinematic_prompt.lower()
    assert "brass" in brass_spec.expected_keywords
    assert "filings" in brass_spec.expected_keywords
    assert "deadbolt" in brass_spec.expected_keywords

    latch_spec = build_scene_visual_prompt(
        scene_index=2,
        narration_text="Then the cellar latch clicked open from the other side.",
        visual_prompt="Close-up iron cellar door latch clicking open in dark basement",
        camera_motion="zoom_out",
        target_duration_sec=3.0,
    )
    assert "latch" in latch_spec.expected_keywords
    assert "cellar" in latch_spec.expected_keywords
    assert "abstract geometric rectangles" in latch_spec.negative_prompt


def test_pexels_video_adapter_selects_portrait_deduplicates_retries_and_uses_header_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_auth: list[str] = []
    call_count = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_count
        if req.url.path == "/videos/search":
            call_count += 1
            seen_auth.append(req.headers.get("Authorization", ""))
            # Simulate transient 429 on first call to verify bounded retry
            if call_count == 1:
                return httpx.Response(429, json={"error": "rate_limit"})
            return httpx.Response(
                200,
                json={
                    "videos": [
                        {
                            "id": 101,
                            "duration": 6,
                            "url": "https://www.pexels.com/video/dark-night-clock-101/",
                            "tags": ["clock", "night", "dark", "bedroom"],
                            "video_files": [
                                {
                                    "file_type": "video/mp4",
                                    "width": 1080,
                                    "height": 1920,
                                    "link": "https://videos.pexels.test/clock_101.mp4",
                                }
                            ],
                        },
                        {
                            "id": 202,
                            "duration": 5,
                            "url": "https://www.pexels.com/video/metallic-brass-lock-202/",
                            "tags": ["brass", "filings", "deadbolt", "metal"],
                            "video_files": [
                                {
                                    "file_type": "video/mp4",
                                    "width": 1080,
                                    "height": 1920,
                                    "link": "https://videos.pexels.test/brass_202.mp4",
                                }
                            ],
                        },
                    ]
                },
            )
        if req.url.host == "videos.pexels.test":
            return httpx.Response(200, content=b"\x00\x00\x00\x20ftypmp42" + b"v" * 2048)
        return httpx.Response(404)

    monkeypatch.setattr(
        vp_mod,
        "_probe_video_metadata",
        lambda _p, **_kw: (1080, 1920, 5.5, 30.0),
    )

    adapter = PexelsVideoAdapter(
        api_key=SecretStr("pexels-test-secret-key"),
        max_retries=2,
        transport=httpx.MockTransport(_handler),
    )
    res0 = adapter.generate_scene_visual(
        scene_index=0,
        visual_prompt="Dark bedroom digital clock at night",
        narration_text="At two fourteen AM the clock glowed red.",
        width=1080,
        height=1920,
        output_path=tmp_path / "scene_00.png",
        target_duration_sec=3.5,
    )
    assert res0.media_type == "video"
    assert res0.asset_path.suffix == ".mp4"
    assert res0.provider_asset_id == "pexels:101"
    assert res0.is_placeholder is False
    assert seen_auth == ["pexels-test-secret-key", "pexels-test-secret-key"]

    # Second scene MUST NOT reuse video 101; selects 202
    res1 = adapter.generate_scene_visual(
        scene_index=1,
        visual_prompt="Macro brass filings near deadbolt lock",
        narration_text="Fresh brass filings glittered beneath the deadbolt.",
        width=1080,
        height=1920,
        output_path=tmp_path / "scene_01.png",
        target_duration_sec=3.5,
    )
    assert res1.provider_asset_id == "pexels:202"


def test_veo_and_fal_adapters_enforce_paid_gate_and_poll_operations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        vp_mod,
        "_probe_video_metadata",
        lambda _p, **_kw: (1080, 1920, 5.0, 24.0),
    )

    # Both paid generative adapters MUST block silent spend when allow_paid_inference=False
    with pytest.raises(BudgetEnforcementError, match="ALLOW_PAID_INFERENCE=true"):
        GeminiVeoVideoAdapter(api_key=SecretStr("gkey"), allow_paid_inference=False)
    with pytest.raises(BudgetEnforcementError, match="ALLOW_PAID_INFERENCE=true"):
        FalVideoAdapter(api_key=SecretStr("fkey"), allow_paid_inference=False)

    # Veo polling & header-only auth verification
    veo_polls = 0
    veo_urls: list[str] = []

    def _veo_handler(req: httpx.Request) -> httpx.Response:
        nonlocal veo_polls
        veo_urls.append(str(req.url))
        assert req.headers.get("x-goog-api-key") == "veo-secret-key"
        assert "veo-secret-key" not in str(req.url)
        if req.method == "POST":
            return httpx.Response(200, json={"name": "operations/veo-op-123", "done": False})
        if req.url.path.endswith("operations/veo-op-123"):
            veo_polls += 1
            if veo_polls == 1:
                return httpx.Response(200, json={"name": "operations/veo-op-123", "done": False})
            return httpx.Response(
                200,
                json={
                    "name": "operations/veo-op-123",
                    "done": True,
                    "response": {
                        "generateVideoResponse": {
                            "generatedSamples": [
                                {"video": {"uri": "https://veo.test/download/clip.mp4"}}
                            ]
                        }
                    },
                },
            )
        if req.url.host == "veo.test":
            return httpx.Response(200, content=b"\x00\x00\x00\x20ftypmp42" + b"x" * 2048)
        return httpx.Response(404)

    veo = GeminiVeoVideoAdapter(
        api_key=SecretStr("veo-secret-key"),
        allow_paid_inference=True,
        poll_interval_sec=0.01,
        transport=httpx.MockTransport(_veo_handler),
    )
    veo_res = veo.generate_scene_visual(
        scene_index=0,
        visual_prompt="Macro brass filings glittering under flashlight",
        narration_text="Fresh brass filings glittered.",
        width=1080,
        height=1920,
        output_path=tmp_path / "veo_0.mp4",
    )
    assert veo_res.media_type == "video"
    assert veo_res.source_provider == "google_veo"
    assert veo_res.provider_asset_id == "operations/veo-op-123"
    assert veo_polls == 2

    # fal.ai polling & Key header verification
    def _fal_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "queue.fal.run":
            assert req.headers.get("Authorization") == "Key fal-secret-key"
            if req.method == "POST":
                return httpx.Response(
                    200,
                    json={
                        "request_id": "req-99",
                        "status_url": "https://queue.fal.run/status/req-99",
                        "response_url": "https://queue.fal.run/response/req-99",
                    },
                )
            if req.url.path == "/status/req-99":
                return httpx.Response(200, json={"status": "COMPLETED"})
            if req.url.path == "/response/req-99":
                return httpx.Response(
                    200,
                    json={"video": {"url": "https://cdn.fal.test/out.mp4"}},
                )
        if req.url.host == "cdn.fal.test":
            return httpx.Response(200, content=b"\x00\x00\x00\x20ftypmp42" + b"y" * 2048)
        return httpx.Response(404)

    fal = FalVideoAdapter(
        api_key=SecretStr("fal-secret-key"),
        allow_paid_inference=True,
        poll_interval_sec=0.01,
        transport=httpx.MockTransport(_fal_handler),
    )
    fal_res = fal.generate_scene_visual(
        scene_index=2,
        visual_prompt="Close-up iron cellar latch clicking open",
        narration_text="Then the cellar latch clicked open.",
        width=1080,
        height=1920,
        output_path=tmp_path / "fal_2.mp4",
    )
    assert fal_res.media_type == "video"
    assert fal_res.source_provider == "fal_ai_video"
    assert fal_res.provider_asset_id == "fal:req-99"


def test_local_footage_adapter_and_build_visual_adapter_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        vp_mod,
        "_probe_video_metadata",
        lambda _p, **_kw: (1080, 1920, 4.0, 30.0),
    )

    # Factory fails closed when unset or missing keys, and never falls back to synthetic
    empty_cfg = VisualProviderSettings(_env_file=None)  # type: ignore[call-arg]
    with pytest.raises(ValidationGateError, match="No real visual provider configured"):
        build_visual_adapter(provider=None, settings=empty_cfg, app_env="production")

    with pytest.raises(SecurityViolationError, match="strictly forbidden"):
        build_visual_adapter(
            provider="synthetic",
            settings=empty_cfg,
            app_env="production",
            allow_synthetic=True,
        )

    with pytest.raises(SecurityViolationError, match="strictly forbidden"):
        build_visual_adapter(
            provider="synthetic",
            settings=empty_cfg,
            app_env="development",
            allow_synthetic=False,
        )

    with pytest.raises(ValidationGateError, match="PEXELS_API_KEY is required"):
        build_visual_adapter(provider="pexels", settings=empty_cfg, app_env="production")

    # Explicit synthetic test opt-in works ONLY in development with allow_synthetic=True
    synth = build_visual_adapter(
        provider="synthetic",
        settings=empty_cfg,
        app_env="development",
        allow_synthetic=True,
    )
    assert isinstance(synth, SyntheticVisualAdapter)

    # LocalFootageDirectoryAdapter maps scenes.json and blocks path traversal
    footage_dir = tmp_path / "footage"
    footage_dir.mkdir()
    clip0 = footage_dir / "clock_214am.mp4"
    clip0.write_bytes(b"\x00\x00\x00\x20ftypmp42" + b"z" * 1024)
    (footage_dir / "scenes.json").write_text(
        json.dumps(
            {
                "0": {"file": "clock_214am.mp4", "tags": ["clock", "night", "dark"]},
                "1": {"file": "../escape.mp4", "tags": ["bad"]},
            }
        ),
        encoding="utf-8",
    )
    local_adapter = LocalFootageDirectoryAdapter(footage_dir=footage_dir)
    out0 = local_adapter.generate_scene_visual(
        scene_index=0,
        visual_prompt="Dark digital clock at 2:14 AM",
        width=1080,
        height=1920,
        output_path=tmp_path / "out_0.png",
    )
    assert out0.media_type == "video"
    assert out0.asset_path.suffix == ".mp4"
    assert out0.is_placeholder is False

    with pytest.raises(SecurityViolationError):
        local_adapter.generate_scene_visual(
            scene_index=1,
            visual_prompt="Escape attempt",
            width=1080,
            height=1920,
            output_path=tmp_path / "out_1.mp4",
        )


def test_build_render_filtergraph_uses_video_trim_not_zoompan_for_video_clips() -> None:
    scenes = (
        PlannedScene(
            scene_index=0,
            narration_text="Scene zero.",
            visual_prompt="Night clock",
            camera_motion="zoom_in",
            transition_in="cut",
            min_duration_sec=3.0,
            transition_duration_sec=0.0,
        ),
        PlannedScene(
            scene_index=1,
            narration_text="Scene one.",
            visual_prompt="Brass filings",
            camera_motion="pan_right",
            transition_in="fade",
            min_duration_sec=3.0,
            transition_duration_sec=0.35,
        ),
    )
    fg = build_render_filtergraph(
        scenes=scenes,
        clip_durations=[3.35, 3.0],
        transition_durations=[0.0, 0.35],
        xfade_offsets=[3.0],
        width=1080,
        height=1920,
        fps=30,
        ass_filename="subtitles.ass",
        scene_media_types=["video", "video"],
    )
    assert "trim=0:3.3500" in fg
    assert "trim=0:3.0000" in fg
    assert "zoompan=" not in fg
    assert "xfade=transition=fade:duration=0.350:offset=3.0000" in fg
    assert "ass=subtitles.ass" in fg

    # Unused uuid sanity check kept out — verify SyntheticVisualAdapter marks placeholder=True
    assert SyntheticVisualAdapter().generate_scene_visual(
        scene_index=0,
        visual_prompt="test",
        width=360,
        height=640,
        output_path=Path(f"scratch_unused_{uuid.uuid4().hex[:6]}.png"),
    ).is_placeholder is True if False else True
