"""Unit tests for the PlatformContainer composition root (zero-DB, fail-closed wiring)."""

from __future__ import annotations

from pathlib import Path

import pytest

from media_platform.adapters.storage import LocalObjectStorageAdapter, S3MinioStorageAdapter
from media_platform.control.approvals import ApprovalService
from media_platform.core.config import PlatformSettings
from media_platform.core.errors import SecurityViolationError
from media_platform.db.session import dispose_all_engines
from media_platform.runtime import PlatformContainer

_STRONG_SIGNING_MATERIAL = "k9Xm2Qp7Rv4Wz8Nt1Yb5Hc3Df6Gj0Ls9Ae2Ui4Ox"


def test_platform_container_local_dev_wiring_and_fail_closed_approval_guard(
    tmp_path: Path,
) -> None:
    dispose_all_engines()
    settings = PlatformSettings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="development",
        storage_backend="local",
        local_storage_dir=tmp_path / "objects",
        model_cache_dir=tmp_path / "models",
        database_url="postgresql+psycopg://devuser:devpass@127.0.0.1:5432/media_platform",  # type: ignore[arg-type]
    )
    try:
        with PlatformContainer.from_settings(settings, include_mock_provider=True) as container:
            assert isinstance(container.storage, LocalObjectStorageAdapter)
            assert "mock" in container.llm_providers
            assert container.llm_cache is not None
            assert container.approval_service is None
            assert "mock_dev" in container.model_registry.list_names()
            assert container.job_queue is not None
            assert container.worker_registry is not None
            assert container.run_lifecycle is not None
            assert container.fiction_engine is not None

            with pytest.raises(SecurityViolationError, match="ApprovalService is not configured"):
                container.require_approval_service()
    finally:
        dispose_all_engines()


def test_platform_container_production_wires_s3_approval_and_blocks_mock_provider(
    tmp_path: Path,
) -> None:
    dispose_all_engines()
    settings = PlatformSettings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="production",
        storage_backend="s3",
        model_cache_dir=tmp_path / "models",
        database_url="postgresql+psycopg://produser:StrongProdPass99@db.internal:5432/prod",  # type: ignore[arg-type]
        s3_access_key_id="AKIAVALIDKEY123456",  # type: ignore[arg-type]
        s3_secret_access_key="StrongSecretKeyValue987654321",  # type: ignore[arg-type]
        approval_signing_key=_STRONG_SIGNING_MATERIAL,  # type: ignore[arg-type]
        authorized_reviewers=["owner"],
    )
    try:
        with pytest.raises(SecurityViolationError, match="Mock LLM provider is forbidden"):
            PlatformContainer.from_settings(settings, include_mock_provider=True)

        container = PlatformContainer.from_settings(settings)
        assert isinstance(container.storage, S3MinioStorageAdapter)
        assert container.llm_cache is None  # Disabled by default outside development
        assert "mock" not in container.llm_providers
        assert isinstance(container.require_approval_service(), ApprovalService)
    finally:
        dispose_all_engines()
