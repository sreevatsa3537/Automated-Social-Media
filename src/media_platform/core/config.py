"""Fail-fast application configuration backed by pydantic-settings."""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from media_platform.core.errors import SecurityViolationError


class PlatformSettings(BaseSettings):
    """Centralized, type-safe configuration loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Runtime
    app_env: Literal["development", "staging", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["console", "json"] = "console"

    # Hard Budget & Inference Safety Defaults
    allow_paid_inference: bool = Field(
        default=False,
        description="Must be explicitly set to true before any non-free inference call can execute.",
    )
    daily_budget_usd: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"))
    per_job_max_cost_usd: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"))

    # Data Plane — PostgreSQL 16
    database_url: SecretStr = Field(
        ...,
        description="SQLAlchemy PostgreSQL connection string (postgresql+psycopg://...).",
    )

    # Data Plane — S3-Compatible Storage (MinIO locally, R2/S3 in cloud)
    s3_endpoint_url: str = Field(default="http://localhost:9000")
    s3_region: str = Field(default="us-east-1")
    s3_bucket: str = Field(default="media-artifacts")
    s3_access_key_id: SecretStr = Field(...)
    s3_secret_access_key: SecretStr = Field(...)

    # Local filesystem scratch & model cache
    scratch_dir: Path = Field(default=Path("./scratch"))
    model_cache_dir: Path = Field(default=Path("./.cache/models"))

    # Optional external LLM provider keys
    gemini_api_key: SecretStr | None = Field(default=None)
    openai_compat_base_url: str | None = Field(default=None)
    openai_compat_api_key: SecretStr | None = Field(default=None)

    @field_validator("database_url")
    @classmethod
    def _reject_sqlite(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip().lower()
        if raw.startswith("sqlite"):
            msg = "SQLite is forbidden by ADR-002. Configure a PostgreSQL 16 DATABASE_URL."
            raise ValueError(msg)
        if not raw.startswith("postgresql"):
            msg = "DATABASE_URL must use a postgresql:// or postgresql+psycopg:// scheme."
            raise ValueError(msg)
        return value


def safe_resolve_path(base_dir: Path, relative_target: str | Path) -> Path:
    """Resolve a path strictly inside `base_dir` to prevent directory traversal attacks."""
    resolved_base = base_dir.resolve()
    candidate = (resolved_base / relative_target).resolve()
    if not candidate.is_relative_to(resolved_base):
        msg = f"Path traversal blocked: '{relative_target}' escapes base directory."
        raise SecurityViolationError(msg, context={"base_dir": str(resolved_base)})
    return candidate


@lru_cache(maxsize=1)
def get_settings() -> PlatformSettings:
    """Return cached PlatformSettings singleton."""
    return PlatformSettings()  # type: ignore[call-arg]
