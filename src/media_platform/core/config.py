"""Fail-fast application configuration backed by pydantic-settings."""

from __future__ import annotations

import json
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from media_platform.core.errors import SecurityViolationError

MIN_SIGNING_KEY_LENGTH = 32

_PLACEHOLDER_SECRET_MARKERS = (
    "change_me",
    "minioadmin",
    "dev-only",
    "placeholder",
    "supersecret",
)

_WINDOWS_RESERVED_STEMS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


class DatabaseSettings(BaseSettings):
    """Minimal database-only settings so Alembic migrations run without S3 credentials."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    database_url: SecretStr = Field(
        ...,
        description="SQLAlchemy PostgreSQL connection string (postgresql+psycopg://...).",
    )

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


class PlatformSettings(DatabaseSettings):
    """Centralized, type-safe configuration loaded from environment variables or .env."""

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

    # Object Storage Backend ('s3' for MinIO/R2/S3, 'local' for single-laptop dev without Docker)
    storage_backend: Literal["s3", "local"] = "s3"
    local_storage_dir: Path = Field(default=Path("./.cache/local_objects"))

    # S3-Compatible Storage (MinIO locally, R2/S3 in cloud)
    s3_endpoint_url: str = Field(default="http://127.0.0.1:9000")
    s3_region: str = Field(default="us-east-1")
    s3_bucket: str = Field(default="media-artifacts")
    s3_access_key_id: SecretStr | None = Field(default=None)
    s3_secret_access_key: SecretStr | None = Field(default=None)

    # Control Plane Approval Security (Control Plane ONLY - never provisioned to remote workers)
    approval_signing_key: SecretStr | None = Field(default=None)
    authorized_reviewers: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # Local filesystem scratch & model cache
    scratch_dir: Path = Field(default=Path("./scratch"))
    model_cache_dir: Path = Field(default=Path("./.cache/models"))

    # Optional external LLM provider keys
    gemini_api_key: SecretStr | None = Field(default=None)
    openai_compat_base_url: str | None = Field(default=None)
    openai_compat_api_key: SecretStr | None = Field(default=None)

    @field_validator("authorized_reviewers", mode="before")
    @classmethod
    def _parse_authorized_reviewers(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    msg = "AUTHORIZED_REVIEWERS JSON value must be a list of reviewer IDs."
                    raise ValueError(msg)
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in stripped.split(",") if item.strip()]
        if isinstance(value, (list, tuple, set, frozenset)):
            return [str(item).strip() for item in value if str(item).strip()]
        msg = "AUTHORIZED_REVIEWERS must be a comma-separated string or list of reviewer IDs."
        raise ValueError(msg)

    @model_validator(mode="after")
    def _validate_storage_and_env_security(self) -> PlatformSettings:
        if self.storage_backend == "s3" and (
            self.s3_access_key_id is None
            or self.s3_secret_access_key is None
            or not self.s3_access_key_id.get_secret_value().strip()
            or not self.s3_secret_access_key.get_secret_value().strip()
        ):
            msg = "S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY are required when STORAGE_BACKEND=s3."
            raise ValueError(msg)

        if self.app_env in {"staging", "production"}:
            if self.storage_backend == "local":
                msg = "STORAGE_BACKEND=local is forbidden in staging/production; configure S3/R2."
                raise ValueError(msg)

            raw_key = (
                self.approval_signing_key.get_secret_value()
                if self.approval_signing_key is not None
                else ""
            )
            if len(raw_key) < MIN_SIGNING_KEY_LENGTH or raw_key != raw_key.strip():
                msg = (
                    f"APPROVAL_SIGNING_KEY (>= {MIN_SIGNING_KEY_LENGTH} chars, no edge whitespace) "
                    f"is required in APP_ENV={self.app_env}."
                )
                raise ValueError(msg)

            if not self.authorized_reviewers:
                msg = f"AUTHORIZED_REVIEWERS must contain at least one reviewer in APP_ENV={self.app_env}."
                raise ValueError(msg)

            secrets_to_check: list[tuple[str, SecretStr | None]] = [
                ("DATABASE_URL", self.database_url),
                ("S3_ACCESS_KEY_ID", self.s3_access_key_id),
                ("S3_SECRET_ACCESS_KEY", self.s3_secret_access_key),
                ("APPROVAL_SIGNING_KEY", self.approval_signing_key),
            ]
            for name, secret in secrets_to_check:
                if secret is None:
                    continue
                lowered = secret.get_secret_value().lower()
                if any(marker in lowered for marker in _PLACEHOLDER_SECRET_MARKERS):
                    msg = f"Placeholder credential detected in {name} for APP_ENV={self.app_env}."
                    raise ValueError(msg)

        return self


def safe_resolve_path(base_dir: Path, relative_target: str | Path) -> Path:
    """Resolve a relative path inside `base_dir`, blocking traversal, symlinks, ADS, and device names."""
    raw = str(relative_target)
    if not raw or "\x00" in raw or any(ord(ch) < 32 for ch in raw):
        msg = "Invalid path target: empty, null byte, or control characters detected."
        raise SecurityViolationError(msg, context={"base_dir": str(base_dir)})

    if ":" in raw:
        msg = f"Path traversal blocked: colon/drive-relative or NTFS stream target '{raw}' is forbidden."
        raise SecurityViolationError(msg, context={"base_dir": str(base_dir)})

    target_path = Path(raw)
    if target_path.is_absolute() or raw.startswith(("/", "\\")):
        msg = f"Path traversal blocked: absolute target '{raw}' is forbidden."
        raise SecurityViolationError(msg, context={"base_dir": str(base_dir)})

    for part in target_path.parts:
        stem = part.split(".")[0].rstrip(" ").upper()
        if stem in _WINDOWS_RESERVED_STEMS:
            msg = f"Unsafe Windows reserved path segment blocked: '{part}'."
            raise SecurityViolationError(msg, context={"base_dir": str(base_dir)})

    resolved_base = base_dir.resolve()
    candidate = (resolved_base / target_path).resolve()
    if not candidate.is_relative_to(resolved_base):
        msg = f"Path traversal blocked: '{raw}' escapes base directory."
        raise SecurityViolationError(msg, context={"base_dir": str(resolved_base)})
    return candidate


@lru_cache(maxsize=1)
def get_settings() -> PlatformSettings:
    """Return cached PlatformSettings singleton."""
    return PlatformSettings()
