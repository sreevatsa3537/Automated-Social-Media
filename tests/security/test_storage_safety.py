"""Security and reliability tests for object key validation, Local & S3 storage adapters."""

from __future__ import annotations

import base64
import hashlib
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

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


def test_local_storage_adapter_atomic_download_signed_url_and_immutable_collision(
    tmp_path: Path,
) -> None:
    with pytest.raises(SecurityViolationError, match="url_signing_key"):
        LocalObjectStorageAdapter(root_dir=tmp_path / "bad", url_signing_key="too-short")

    store = LocalObjectStorageAdapter(
        root_dir=tmp_path / "store",
        base_http_url="http://127.0.0.1:8000/artifacts",
        url_signing_key="local-dev-url-signing-key-32-chars-minimum",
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
    qs = parse_qs(urlparse(signed_url).query)
    exp = int(qs["exp"][0])
    sig = qs["sig"][0]
    assert store.verify_presigned_url_signature(object_key=key, expires_at=exp, signature=sig)
    assert not store.verify_presigned_url_signature(
        object_key=key, expires_at=exp, signature="0" * 64
    )
    assert not store.verify_presigned_url_signature(
        object_key=key, expires_at=exp, signature=sig, now_unix=exp + 1
    )

    with pytest.raises(ValueError, match="expires_in_seconds"):
        store.generate_presigned_url(key, expires_in_seconds=MAX_PRESIGNED_URL_TTL_SECONDS + 1)

    store.delete_object(key)
    assert store.exists(key) is False


def test_local_storage_blocks_intra_root_symlink_target(tmp_path: Path) -> None:
    root = tmp_path / "store"
    store = LocalObjectStorageAdapter(root_dir=root)
    store.ensure_bucket()

    real_file = root / "real.bin"
    real_file.write_bytes(b"real-bytes")
    link_file = root / "alias.bin"
    try:
        link_file.symlink_to(real_file)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this Windows host.")

    with pytest.raises(SecurityViolationError, match="Symlink target rejected"):
        store.exists("alias.bin")


class _FakeS3Client:
    """In-memory stub verifying single-PUT, multipart checksums, IfNoneMatch, and abort cleanup."""

    def __init__(self, *, fail_on_part: int | None = None) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str], str]] = {}
        self.put_calls: list[dict[str, Any]] = []
        self.active_uploads: dict[str, tuple[str, dict[str, str], dict[int, tuple[bytes, bytes]]]] = {}
        self.aborted_uploads: list[tuple[str, str]] = []
        self._fail_on_part = fail_on_part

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

    def create_multipart_upload(self, **kwargs: Any) -> dict[str, Any]:
        upload_id = f"up-{uuid.uuid4().hex[:8]}"
        self.active_uploads[upload_id] = (
            str(kwargs["Key"]),
            dict(kwargs.get("Metadata", {})),
            {},
        )
        return {"UploadId": upload_id}

    def upload_part(self, **kwargs: Any) -> dict[str, Any]:
        part_num = int(kwargs["PartNumber"])
        if self._fail_on_part == part_num:
            raise RuntimeError("Simulated mid-stream network reset")
        upload_id = str(kwargs["UploadId"])
        body: bytes = kwargs["Body"]
        raw_digest = hashlib.sha256(body).digest()
        expected_b64 = base64.b64encode(raw_digest).decode("ascii")
        assert kwargs["ChecksumAlgorithm"] == "SHA256"
        assert kwargs["ChecksumSHA256"] == expected_b64
        self.active_uploads[upload_id][2][part_num] = (body, raw_digest)
        return {"ETag": f'"etag-{part_num}"'}

    def complete_multipart_upload(self, **kwargs: Any) -> dict[str, Any]:
        upload_id = str(kwargs["UploadId"])
        key, meta, parts = self.active_uploads.pop(upload_id)
        if kwargs.get("IfNoneMatch") == "*" and key in self.objects:
            raise ClientError(
                {
                    "Error": {"Code": "PreconditionFailed", "Message": "Exists"},
                    "ResponseMetadata": {"HTTPStatusCode": 412},
                },
                "CompleteMultipartUpload",
            )
        ordered = [parts[n] for n in sorted(parts)]
        full_body = b"".join(chunk for chunk, _ in ordered)
        composite = hashlib.sha256(b"".join(dig for _, dig in ordered)).digest()
        composite_b64 = f"{base64.b64encode(composite).decode('ascii')}-{len(ordered)}"
        self.objects[key] = (full_body, meta, composite_b64)
        return {"ChecksumSHA256": composite_b64}

    def abort_multipart_upload(self, *, Bucket: str, Key: str, UploadId: str) -> dict[str, Any]:
        _ = Bucket
        self.active_uploads.pop(UploadId, None)
        self.aborted_uploads.append((Key, UploadId))
        return {}

    def head_object(self, *, Bucket: str, Key: str, **_: Any) -> dict[str, Any]:
        _ = Bucket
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
        _ = bucket
        body, _, _ = self.objects[key]
        Path(filename).write_bytes(body)

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        _ = Bucket
        self.objects.pop(Key, None)
        return {}

    def generate_presigned_url(
        self, method: str, *, Params: dict[str, str], ExpiresIn: int
    ) -> str:
        _ = method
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


def test_s3_adapter_multipart_create_only_collision_and_abort_cleanup(tmp_path: Path) -> None:
    fake = _FakeS3Client()
    adapter = S3MinioStorageAdapter(
        endpoint_url="http://127.0.0.1:9000",
        region="us-east-1",
        bucket="media-artifacts",
        access_key_id="k",
        secret_access_key="s",
        client=fake,  # type: ignore[arg-type]
        single_put_max_bytes=10,
        multipart_part_size=8,
    )

    large1 = tmp_path / "large1.mp4"
    large1.write_bytes(b"0123456789abcdefghij")  # 20 bytes -> 3 parts (8 + 8 + 4)
    large2 = tmp_path / "large2.mp4"
    large2.write_bytes(b"ZZZZZZZZZZZZZZZZZZZZ")  # Same length, different bytes

    key = build_content_addressed_key(
        workspace_id=uuid.uuid4(),
        artifact_type="final_video",
        sha256_hash=compute_sha256(large1),
        extension="mp4",
    )

    ref1 = adapter.upload_file_verified(large1, key, immutable=True)
    assert adapter.exists(key) is True

    # Identical multipart re-upload hits 412, verifies composite SHA-256, aborts duplicate upload
    ref2 = adapter.upload_file_verified(large1, key, immutable=True)
    assert ref2.sha256_hash == ref1.sha256_hash
    assert len(fake.aborted_uploads) == 1

    # Conflicting multipart upload at same key fails closed and aborts
    with pytest.raises(SecurityViolationError, match="integrity mismatch"):
        adapter.upload_file_verified(large2, key, immutable=True)
    assert len(fake.aborted_uploads) == 2

    # Mid-stream failure aborts upload so no orphaned parts leak
    failing_fake = _FakeS3Client(fail_on_part=2)
    failing_adapter = S3MinioStorageAdapter(
        endpoint_url="http://127.0.0.1:9000",
        region="us-east-1",
        bucket="media-artifacts",
        access_key_id="k",
        secret_access_key="s",
        client=failing_fake,  # type: ignore[arg-type]
        single_put_max_bytes=10,
        multipart_part_size=8,
    )
    with pytest.raises(RuntimeError, match="Simulated mid-stream"):
        failing_adapter.upload_file_verified(large1, key, immutable=True)
    assert len(failing_fake.aborted_uploads) == 1
    assert failing_fake.active_uploads == {}
