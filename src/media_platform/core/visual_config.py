"""Visual-production provider configuration (fail-closed; never defaults to synthetic placeholders)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

VisualProviderName = Literal["pexels", "veo", "fal", "local_footage", "synthetic"]

DEFAULT_VEO_MODEL = "veo-3.0-generate-001"
DEFAULT_FAL_MODEL = "fal-ai/wan/v2.1/1.3b/text-to-video"


class VisualProviderSettings(BaseSettings):
    """Environment-backed configuration for real scene-specific visual generation/retrieval."""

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

    # Free-tier stock video footage (Pexels Video API, $0.00)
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

    # Budget safety mirror (paid video generation models require explicit opt-in)
    allow_paid_inference: bool = Field(default=False)
