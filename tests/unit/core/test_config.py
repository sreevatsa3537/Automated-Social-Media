"""Unit tests for Phase 1 core configuration, DB engine caching, and error semantics."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from media_platform.core.config import DatabaseSettings, PlatformSettings
from media_platform.core.errors import (
    BudgetEnforcementError,
    SecurityViolationError,
    TransientProviderError,
)
from media_platform.db.session import dispose_all_engines, get_session_factory


def _base_env() -> dict[str, str]:
    return {
        "database_url": "postgresql+psycopg://user:supersecret@127.0.0.1:5432/media_platform",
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


def test_database_settings_loads_without_s3_credentials() -> None:
    db_cfg = DatabaseSettings(
        _env_file=None,  # type: ignore[call-arg]
        database_url="postgresql+psycopg://user:pass@127.0.0.1:5432/media_platform",  # type: ignore[arg-type]
    )
    assert db_cfg.database_url.get_secret_value().startswith("postgresql+psycopg://")


def test_s3_backend_requires_s3_credentials_while_local_dev_allows_omission() -> None:
    with pytest.raises(ValidationError, match="S3_ACCESS_KEY_ID"):
        PlatformSettings(
            _env_file=None,  # type: ignore[call-arg]
            database_url="postgresql+psycopg://user:pass@127.0.0.1:5432/media_platform",  # type: ignore[arg-type]
            storage_backend="s3",
        )

    local_settings = PlatformSettings(
        _env_file=None,  # type: ignore[call-arg]
        database_url="postgresql+psycopg://user:pass@127.0.0.1:5432/media_platform",  # type: ignore[arg-type]
        storage_backend="local",
    )
    assert local_settings.storage_backend == "local"


def test_production_rejects_local_storage_missing_reviewers_and_placeholders() -> None:
    with pytest.raises(ValidationError, match="STORAGE_BACKEND=local is forbidden"):
        PlatformSettings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="production",
            storage_backend="local",
            database_url="postgresql+psycopg://produser:StrongProdPass99@db.internal:5432/prod",  # type: ignore[arg-type]
            approval_signing_key="a" * 40,  # type: ignore[arg-type]
            authorized_reviewers=["owner"],
        )

    with pytest.raises(ValidationError, match="APPROVAL_SIGNING_KEY"):
        PlatformSettings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="production",
            storage_backend="s3",
            database_url="postgresql+psycopg://produser:StrongProdPass99@db.internal:5432/prod",  # type: ignore[arg-type]
            s3_access_key_id="AKIAVALIDKEY123456",  # type: ignore[arg-type]
            s3_secret_access_key="StrongSecretKeyValue987654321",  # type: ignore[arg-type]
            authorized_reviewers=["owner"],
        )

    with pytest.raises(ValidationError, match="AUTHORIZED_REVIEWERS"):
        PlatformSettings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="production",
            storage_backend="s3",
            database_url="postgresql+psycopg://produser:StrongProdPass99@db.internal:5432/prod",  # type: ignore[arg-type]
            s3_access_key_id="AKIAVALIDKEY123456",  # type: ignore[arg-type]
            s3_secret_access_key="StrongSecretKeyValue987654321",  # type: ignore[arg-type]
            approval_signing_key="b" * 40,  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError, match="Placeholder credential detected"):
        PlatformSettings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="production",
            storage_backend="s3",
            database_url="postgresql+psycopg://produser:change_me_local@db.internal:5432/prod",  # type: ignore[arg-type]
            s3_access_key_id="AKIAVALIDKEY123456",  # type: ignore[arg-type]
            s3_secret_access_key="StrongSecretKeyValue987654321",  # type: ignore[arg-type]
            approval_signing_key="b" * 40,  # type: ignore[arg-type]
            authorized_reviewers=["owner"],
        )


def test_secrets_are_redacted_in_settings_repr() -> None:
    settings = PlatformSettings(_env_file=None, **_base_env())  # type: ignore[arg-type]
    assert "supersecret" not in repr(settings)
    assert "miniopassword" not in repr(settings)


def test_get_session_factory_reuses_cached_engine() -> None:
    dispose_all_engines()
    settings = PlatformSettings(_env_file=None, **_base_env())  # type: ignore[arg-type]
    try:
        f1 = get_session_factory(settings)
        f2 = get_session_factory(settings)
        assert f1.kw["bind"] is f2.kw["bind"]
    finally:
        dispose_all_engines()


def test_error_retryable_flags() -> None:
    assert TransientProviderError("timeout").retryable is True
    assert BudgetEnforcementError("cap hit").retryable is False
    assert SecurityViolationError("hash mismatch").retryable is False
