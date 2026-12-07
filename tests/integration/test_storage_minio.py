"""Live MinIO integration tests for checksummed uploads, immutability, and atomic downloads."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from media_platform.adapters.storage import S3MinioStorageAdapter, compute_sha256
from media_platform.core.errors import SecurityViolationError
from media_platform.ports.storage import build_content_addressed_key

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with MinIO running to execute.",
    ),
]


def _make_minio_adapter() -> S3MinioStorageAdapter:
    return S3MinioStorageAdapter(
        endpoint_url=os.environ.get("S3_ENDPOINT_URL", "http://127.0.0.1:9000"),
        region=os.environ.get("S3_REGION", "us-east-1"),
        bucket=os.environ.get("S3_BUCKET", "media-artifacts"),
        access_key_id=os.environ.get("S3_ACCESS_KEY_ID", "minioadmin"),
        secret_access_key=os.environ.get("S3_SECRET_ACCESS_KEY", "minioadmin_change_me"),
    )


def test_minio_upload_immutability_and_atomic_download(tmp_path: Path) -> None:
    adapter = _make_minio_adapter()
    adapter.ensure_bucket()

    src = tmp_path / "sample.mp4"
    src.write_bytes(b"real-minio-integration-payload-" + uuid.uuid4().bytes)
    alt = tmp_path / "alt.mp4"
    alt.write_bytes(b"different-minio-payload-" + uuid.uuid4().bytes)

    key = build_content_addressed_key(
        workspace_id=uuid.uuid4(),
        artifact_type="final_video",
        sha256_hash=compute_sha256(src),
        extension="mp4",
    )

    try:
        ref = adapter.upload_file_verified(src, key, content_type="video/mp4", immutable=True)
        assert adapter.exists(key) is True

        # Idempotent duplicate upload of same content
        ref2 = adapter.upload_file_verified(src, key, content_type="video/mp4", immutable=True)
        assert ref2.sha256_hash == ref.sha256_hash

        # Conflicting overwrite blocked
        with pytest.raises(SecurityViolationError, match="integrity mismatch"):
            adapter.upload_file_verified(alt, key, immutable=True)

        # Atomic download preserves existing valid file on bad expected hash
        dest = tmp_path / "out.mp4"
        dest.write_bytes(b"existing-good-copy")
        with pytest.raises(SecurityViolationError, match="SHA-256 verification failed"):
            adapter.download_file_verified(key, dest, expected_sha256="0" * 64)
        assert dest.read_bytes() == b"existing-good-copy"

        # Valid download succeeds
        adapter.download_file_verified(key, dest, expected_sha256=ref.sha256_hash)
        assert dest.read_bytes() == src.read_bytes()
    finally:
        adapter.delete_object(key)
        assert adapter.exists(key) is False
