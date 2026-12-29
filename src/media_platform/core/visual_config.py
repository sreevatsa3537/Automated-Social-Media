"""Visual & local-TTS provider configuration (fail-closed; never defaults to placeholders)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

VisualProviderName = Literal[
    "sd_cpp",
    "muapi",
    "open_gen_ai",
    "wan2gp",
    "hybrid",
    "pexels",
    "veo",
    "fal",
    "local_footage",
    "synthetic",
]

DEFAULT_VEO_MODEL = "veo-3.0-generate-001"
DEFAULT_FAL_MODEL = "fal-ai/wan/v2.1/1.3b/text-to-video"
DEFAULT_MUAPI_T2V_MODEL = "seedance-2.0"
DEFAULT_MUAPI_I2V_MODEL = "kling-v2.1-i2v"
DEFAULT_MUAPI_T2I_MODEL = "flux-dev"
DEFAULT_WANGP_MODEL = "t2v_1.3B"
DEFAULT_VOICESTUDIO_MODEL = "omnivoice"


class VisualProviderSettings(BaseSettings):
    """Environment-backed configuration for Open-Generative-AI, cloud, stock, and local visuals."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Provider selection: leave unset to force explicit selection; never silently falls back.
    visual_provider: VisualProviderName | None = Field(default=None)
    visual_model: str | None = Field(default=None)
    visual_timeout_sec: float = Field(default=300.0, gt=5.0, le=1800.0)
    visual_max_retries: int = Field(default=2, ge=0, le=5)

    # Open-Generative-AI Engine 1: stable-diffusion.cpp (`sd-cli`) local Vulkan/CPU/Metal keyframes
    open_generative_ai_local_ai_dir: Path | None = Field(default=None)
    sd_cpp_bin: str | None = Field(default=None)
    sd_cpp_model: Path | None = Field(default=None)
    sd_cpp_vae: Path | None = Field(default=None)
    sd_cpp_llm: Path | None = Field(default=None)
    sd_cpp_steps: int = Field(default=12, ge=1, le=100)
    sd_cpp_cfg_scale: float = Field(default=5.0, ge=1.0, le=20.0)
    sd_cpp_sampling_method: str = Field(default="euler_a")
    sd_cpp_gen_width: int = Field(default=576, ge=256, le=2048)
    sd_cpp_gen_height: int = Field(default=1024, ge=256, le=2048)

    # Open-Generative-AI Cloud Gateway: MuAPI.ai (420+ models) or self-hosted studio proxy
    muapi_api_key: SecretStr | None = Field(default=None)
    muapi_base_url: str = Field(default="https://api.muapi.ai")
    muapi_mode: Literal["t2v", "i2v", "t2i"] = Field(default="t2v")
    muapi_t2v_model: str = Field(default=DEFAULT_MUAPI_T2V_MODEL)
    muapi_i2v_model: str = Field(default=DEFAULT_MUAPI_I2V_MODEL)
    muapi_t2i_model: str = Field(default=DEFAULT_MUAPI_T2I_MODEL)

    # Open-Generative-AI Engine 2: Wan2GP (local CUDA/ROCm folder or remote MCP streamable-HTTP)
    wangp_mcp_url: str | None = Field(default=None)
    wangp_dir: Path | None = Field(default=None)
    wangp_python_bin: str | None = Field(default=None)
    wangp_model_type: str = Field(default=DEFAULT_WANGP_MODEL)

    # Hybrid Keyframe -> Image-to-Video settings
    hybrid_keyframe_provider: Literal["sd_cpp", "muapi"] = Field(default="sd_cpp")
    hybrid_video_provider: Literal["muapi", "veo", "fal", "wan2gp"] = Field(default="muapi")
    hybrid_hero_scenes: str = Field(default="0,-1")

    # Retained Option 2: Free-tier stock video footage (Pexels Video API, $0.00)
    pexels_api_key: SecretStr | None = Field(default=None)
    pexels_base_url: str = Field(default="https://api.pexels.com")

    # Google Gemini Veo text-to-video API (reuses GEMINI_API_KEY)
    gemini_api_key: SecretStr | None = Field(default=None)
    gemini_base_url: str = Field(default="https://generativelanguage.googleapis.com/v1beta")

    # fal.ai text-to-video queue API (Wan 2.1 / Kling / LTX-Video)
    fal_key: SecretStr | None = Field(default=None)
    fal_queue_base_url: str = Field(default="https://queue.fal.run")

    # Local real footage directory (user-supplied or locally generated .mp4/.mov clips)
    visual_local_dir: Path | None = Field(default=None)

    # Local VoiceStudio TTS server (debpalash/VoiceStudio, Vulkan/CPU OpenAI-compatible API)
    voicestudio_base_url: str = Field(default="http://127.0.0.1:3900")
    voicestudio_api_key: SecretStr | None = Field(default=None)
    voicestudio_model: str = Field(default=DEFAULT_VOICESTUDIO_MODEL)

    # Budget safety mirror (paid cloud generation models require explicit opt-in)
    allow_paid_inference: bool = Field(default=False)
