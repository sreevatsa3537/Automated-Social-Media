"""Unit tests for Phase 1 core configuration, secret hygiene, path safety, and errors."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from media_platform.core.config import PlatformSettings, safe_resolve_path
from media_platform.core.errors import (
    BudgetEnforcementError,
    SecurityViolationError,
    TransientProviderError,
)
from media_platform.core.logging import _redact_secrets


def _base_env() -> dict[str, str]:
    return {
        "database_url": "postgresql+psycopg://user:supersecret@localhost:5432/media_platform",
        "s3_access_key_id": "minioadmin",
        "s3_secret_access_key": "miniopassword",
    }


def test_paid_inference_defaults_to_false() -> None:
    settings = PlatformSettings(_env_file=None, **_base_env())  # type: ignore[arg-type]
    assert settings.allow_paid_inference is False
    assert settings.daily_budget_usd == Decimal("0.00")
    assert settings.per_job_max_cost_usd == Decimal("0.00")


def test_sqlite_url_is_rejected_by_adr_002() -> None:
    env = _base_env()
    env["database_url"] = "sqlite:///./local.db"
    with pytest.raises(ValidationError, match="SQLite is forbidden"):
        PlatformSettings(_env_file=None, **env)  # type: ignore[arg-type]


def test_secrets_are_redacted_in_repr_and_logs() -> None:
    settings = PlatformSettings(_env_file=None, **_base_env())  # type: ignore[arg-type]
    assert "supersecret" not in repr(settings)
    assert "miniopassword" not in repr(settings)

    redacted = _redact_secrets(
        None,
        "info",
        {
            "event": "test",
            "api_key": "sk-live-12345",
            "db_secret": SecretStr("hidden"),
            "safe_field": "visible",
        },
    )
    assert redacted["api_key"] == "***REDACTED***"
    assert redacted["db_secret"] == "***REDACTED***"
    assert redacted["safe_field"] == "visible"


def test_safe_resolve_path_blocks_traversal(tmp_path: Path) -> None:
    inside = safe_resolve_path(tmp_path, "episodes/ep1.mp4")
    assert inside.is_relative_to(tmp_path.resolve())

    with pytest.raises(SecurityViolationError, match="Path traversal blocked"):
        safe_resolve_path(tmp_path, "../../etc/passwd")


def test_error_retryable_flags() -> None:
    assert TransientProviderError("timeout").retryable is True
    assert BudgetEnforcementError("cap hit").retryable is False
    assert SecurityViolationError("hash mismatch").retryable is False
