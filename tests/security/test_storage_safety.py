"""Security and reliability tests for object key validation, Local & S3 storage adapters."""

from __future__ import annotations

import base64
import hashlib
import uuid
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from media_platform.adapters.storage import (
    LocalObjectStorageAdapter,
    S3MinioStorageAdapter,
    compute_sha256,
)
from media_platform.core.errors import SecurityViolationError
from media_platform.ports.storage import (
    MAX_PRESIGNED_URL_TTL_SECONDS,
    build_content_addressed_key,
    validate_object_key,
)


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "/leading/slash.mp4",
        "../escape.mp4",
        "workspaces/a/../b.mp4",
        "workspaces/a/./b.mp4",
        "workspaces\\backslash.mp4",
        "workspaces//double.mp4",
        "workspaces/trailing/",
        "bad\x00key.mp4",
        "spaces not allowed.mp4",
    ],
)
def test_validate_object_key_rejects_unsafe_keys(bad_key: str) -> None:
    with pytest.raises(SecurityViolationError):
        validate_object_key(bad_key)


def test_build_content_addressed_key_is_workspace_scoped() -> None:
    ws_id = uuid.uuid4()
    digest = "ab" + ("0" * 62)
    key = build_content_addressed_key(
        workspace_id=ws_id,
        artifact_type="final_video",
        sha256_hash=digest,
        extension=".mp4",
    )
    assert key == f"workspaces/{ws_id}/artifacts/final_video/ab/{digest}.mp4"


def test_local_storage_adapter_atomic_download_and_immutable_collision(tmp_path: Path) -> None:
    store = LocalObjectStorageAdapter(
        root_dir=tmp_path / "store",
        base_http_url="http://127.0.0.1:8000/artifacts",
        url_signing_key="a" * 32,
    )
    store.ensure_bucket()

    src_a = tmp_path / "a.bin"
    src_a.write_bytes(b"original-video-bytes")
    src_b = tmp_path / "b.bin"
    src_b.write_bytes(b"different-video-bytes")

    key = build_content_addressed_key(
        workspace_id=uuid.uuid4(),
        artifact_type="final_video",
        sha256_hash=compute_sha256(src_a),
        extension="mp4",
    )
    ref1 = store.upload_file_verified(src_a, key, content_type="video/mp4", immutable=True)
    ref2 = store.upload_file_verified(src_a, key, content_type="video/mp4", immutable=True)
    assert ref1.sha256_hash == ref2.sha256_hash
    assert store.exists(key) is True

    # Different bytes at same immutable key must fail closed
    with pytest.raises(SecurityViolationError, match="integrity mismatch"):
        store.upload_file_verified(src_b, key, immutable=True)

    # Corrupted expected hash must NOT clobber an existing valid destination file
    dest = tmp_path / "downloads" / "existing.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"known-good-local-copy")

    with pytest.raises(SecurityViolationError, match="SHA-256 verification failed"):
        store.download_file_verified(key, dest, expected_sha256="f" * 64)

    assert dest.read_bytes() == b"known-good-local-copy"
    assert list(dest.parent.glob("*.tmp")) == []

    # Valid hash replaces cleanly
    store.download_file_verified(key, dest, expected_sha256=ref1.sha256_hash)
    assert dest.read_bytes() == b"original-video-bytes"

    signed_url = store.generate_presigned_url(key, expires_in_seconds=300)
    assert signed_url.startswith("http://127.0.0.1:8000/artifacts/")
    assert "sig=" in signed_url

    with pytest.raises(ValueError, match="expires_in_seconds"):
        store.generate_presigned_url(key, expires_in_seconds=MAX_PRESIGNED_URL_TTL_SECONDS + 1)

    store.delete_object(key)
    assert store.exists(key) is False


class _FakeS3Client:
    """In-memory stub verifying server-side checksums, IfNoneMatch, and atomic downloads."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str], str]] = {}
        self.put_calls: list[dict[str, Any]] = []

    def head_bucket(self, *, Bucket: str) -> dict[str, Any]:
        return {"Bucket": Bucket}

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self.put_calls.append(kwargs)
        key = str(kwargs["Key"])
        if kwargs.get("IfNoneMatch") == "*" and key in self.objects:
            raise ClientError(
                {
                    "Error": {"Code": "PreconditionFailed", "Message": "Exists"},
                    "ResponseMetadata": {"HTTPStatusCode": 412},
                },
                "PutObject",
            )
        body = kwargs["Body"].read()
        b64 = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        assert kwargs["ChecksumAlgorithm"] == "SHA256"
        assert kwargs["ChecksumSHA256"] == b64
        self.objects[key] = (body, dict(kwargs.get("Metadata", {})), b64)
        return {"ChecksumSHA256": b64}

    def head_object(self, *, Bucket: str, Key: str, **_: Any) -> dict[str, Any]:
        if Key not in self.objects:
            raise ClientError(
                {
                    "Error": {"Code": "404", "Message": "Not Found"},
                    "ResponseMetadata": {"HTTPStatusCode": 404},
                },
                "HeadObject",
            )
        body, meta, b64 = self.objects[Key]
        return {"ContentLength": len(body), "Metadata": meta, "ChecksumSHA256": b64}

    def download_file(self, bucket: str, key: str, filename: str) -> None:
        body, _, _ = self.objects[key]
        Path(filename).write_bytes(body)

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.objects.pop(Key, None)
        return {}

    def generate_presigned_url(
        self, method: str, *, Params: dict[str, str], ExpiresIn: int
    ) -> str:
        return f"http://127.0.0.1:9000/{Params['Bucket']}/{Params['Key']}?expires={ExpiresIn}"


def test_s3_adapter_sends_sha256_if_none_match_and_preserves_file_on_corrupt_download(
    tmp_path: Path,
) -> None:
    fake = _FakeS3Client()
    adapter = S3MinioStorageAdapter(
        endpoint_url="http://127.0.0.1:9000",
        region="us-east-1",
        bucket="media-artifacts",
        access_key_id="k",
        secret_access_key="s",
        client=fake,  # type: ignore[arg-type]
    )

    f1 = tmp_path / "v1.mp4"
    f1.write_bytes(b"mp4-payload-1")
    f2 = tmp_path / "v2.mp4"
    f2.write_bytes(b"mp4-payload-different")

    key = build_content_addressed_key(
        workspace_id=uuid.uuid4(),
        artifact_type="final_video",
        sha256_hash=compute_sha256(f1),
        extension="mp4",
    )
    ref = adapter.upload_file_verified(f1, key, content_type="video/mp4", immutable=True)
    assert fake.put_calls[0]["IfNoneMatch"] == "*"

    # Duplicate upload hits 412 -> verified via head_object -> succeeds idempotently
    ref_dup = adapter.upload_file_verified(f1, key, content_type="video/mp4", immutable=True)
    assert ref_dup.sha256_hash == ref.sha256_hash

    # Mismatched immutable upload hits 412 -> fails closed
    with pytest.raises(SecurityViolationError, match="integrity mismatch"):
        adapter.upload_file_verified(f2, key, immutable=True)

    # Corrupted download leaves existing valid file intact and cleans up tmp file
    dest = tmp_path / "existing.mp4"
    dest.write_bytes(b"valid-previous-file")
    with pytest.raises(SecurityViolationError, match="SHA-256 verification failed"):
        adapter.download_file_verified(key, dest, expected_sha256="0" * 64)
    assert dest.read_bytes() == b"valid-previous-file"
    assert list(tmp_path.glob("*.tmp")) == []

    # Presigned URL bounds check
    url = adapter.generate_presigned_url(key, expires_in_seconds=600)
    assert "expires=600" in url
    with pytest.raises(ValueError, match="expires_in_seconds"):
        adapter.generate_presigned_url(key, expires_in_seconds=0)
