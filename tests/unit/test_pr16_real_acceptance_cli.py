"""Unit tests for Stage 6 real-provider acceptance script fail-closed guards (zero live calls)."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.visual_config import VisualProviderSettings
from media_platform.ports.media import SceneVisualResult

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "run_pr16_real_acceptance.py"


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("run_pr16_real_acceptance_mod", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_real_acceptance_rejects_synthetic_tts_and_placeholder_visual_results(
    tmp_path: Path,
) -> None:
    mod = _load_script()
    cfg = VisualProviderSettings(_env_file=None)  # type: ignore[call-arg]

    # Synthetic TTS must be rejected
    with pytest.raises(ValidationGateError, match="forbids TTS='synthetic'"):
        mod.build_real_tts(tts_choice="synthetic", visual_cfg=cfg)

    # Opt-in Gemini QA without GEMINI_API_KEY fails closed; disabled returns None
    assert mod.build_opt_in_gemini_qa(enable_gemini_qa=False) is None
    with pytest.raises(ValidationGateError, match="GEMINI_API_KEY"):
        mod.build_opt_in_gemini_qa(enable_gemini_qa=True, gemini_api_key="")

    # Placeholder visual result rejected by assert_no_placeholder_visuals
    dummy = tmp_path / "dummy.png"
    dummy.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    fake_res = type(
        "_FakeProdRes",
        (),
        {
            "scene_visual_results": (
                SceneVisualResult(
                    scene_index=0,
                    image_path=dummy,
                    media_type="image",
                    width=576,
                    height=1024,
                    sha256_hash="a" * 64,
                    source_provider="local_synthetic_visual",
                    model_id="synthetic",
                    params_hash="b" * 64,
                    is_placeholder=True,
                ),
            )
        },
    )()
    with pytest.raises(SecurityViolationError, match="placeholder/synthetic visual"):
        mod.assert_no_placeholder_visuals(fake_res)

    # Two consecutive packages share Maya, rotary_telephone, and ShotPlanBatch
    ep1, ep2 = mod.build_two_episode_acceptance_packages(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        tts_provider="voicestudio",
        voice_profile_id="prof_narrator_01",
    )
    assert ep1.shot_plan_batch is not None and len(ep1.shot_plan_batch.shots) == 2
    assert ep2.shot_plan_batch is not None and len(ep2.shot_plan_batch.shots) == 2
    assert ep1.source_reference_id == "real-accept:ep-001"
    assert ep2.source_reference_id == "real-accept:ep-002"
