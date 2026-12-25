"""S3 / MinIO ObjectStoragePort with server-side SHA-256, create-only multipart, and atomic downloads."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import os
import uuid
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from media_platform.core.errors import SecurityViolationError
from media_platform.ports.storage import (
    MAX_PRESIGNED_URL_TTL_SECONDS,
    ArtifactRef,
    validate_object_key,
    validate_sha256_hex,
)

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming hash chunks
SINGLE_PUT_MAX_BYTES = 256 * 1024 * 1024  # 256 MiB atomic single-PUT threshold
MULTIPART_PART_SIZE = 64 * 1024 * 1024  # 64 MiB deterministic part size for >256 MiB files


def compute_sha256(file_path: Path) -> str:
    """Stream-compute SHA-256 hex digest without loading large MP4/WAV files into RAM."""
    hex_digest, _ = _compute_sha256_pair(file_path)
    return hex_digest


def _compute_sha256_pair(file_path: Path) -> tuple[str, str]:
    """Return (hex_digest, base64_digest) in a single streaming pass."""
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        while chunk := fh.read(CHUNK_SIZE):
            digest.update(chunk)
    raw = digest.digest()
    return raw.hex(), base64.b64encode(raw).decode("ascii")


def _fsync_file(file_path: Path) -> None:
    """Flush file data to storage prior to atomic rename (cross-platform safe)."""
    with file_path.open("r+b") as fh:
        fh.flush()
        os.fsync(fh.fileno())


def _fsync_directory_best_effort(dir_path: Path) -> None:
    """Flush directory entry metadata on POSIX filesystems after atomic rename."""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        fd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _client_error_status(exc: ClientError) -> tuple[str, int]:
    err = exc.response.get("Error", {})
    meta = exc.response.get("ResponseMetadata", {})
    code = str(err.get("Code", ""))
    status = int(meta.get("HTTPStatusCode", 0))
    return code, status


class S3MinioStorageAdapter:
    """Content-verified, create-only S3/MinIO adapter obeying ObjectStoragePort."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        region: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        client: S3Client | None = None,
        single_put_max_bytes: int = SINGLE_PUT_MAX_BYTES,
        multipart_part_size: int = MULTIPART_PART_SIZE,
    ) -> None:
        self._bucket = bucket
        self._single_put_max_bytes = single_put_max_bytes
        self._multipart_part_size = multipart_part_size
        self._client: S3Client = client or boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=10,
                read_timeout=60,
            ),
        )

    def ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except ClientError as exc:
            code, status = _client_error_status(exc)
            if status == 404 or code in {"404", "NoSuchBucket", "NotFound"}:
                self._client.create_bucket(Bucket=self._bucket)
            else:
                raise

    def _verify_existing_object(
        self,
        object_key: str,
        *,
        expected_checksums_b64: Collection[str],
        expected_byte_size: int,
    ) -> None:
        """Strictly verify server-computed ChecksumSHA256 and ContentLength."""
        head = self._client.head_object(Bucket=self._bucket, Key=object_key, ChecksumMode="ENABLED")
        actual_size = int(head.get("ContentLength", -1))
        server_b64 = str(head.get("ChecksumSHA256", "")).strip()

        if not server_b64:
            msg = f"Existing immutable object '{object_key}' lacks server-verified ChecksumSHA256."
            raise SecurityViolationError(
                msg,
                context={"object_key": object_key, "actual_size": actual_size},
            )

        size_ok = actual_size == expected_byte_size
        hash_ok = any(hmac.compare_digest(server_b64, expected) for expected in expected_checksums_b64)
        if not (size_ok and hash_ok):
            msg = f"Immutable object integrity mismatch for existing key '{object_key}'."
            raise SecurityViolationError(
                msg,
                context={
                    "object_key": object_key,
                    "expected_size": expected_byte_size,
                    "actual_size": actual_size,
                },
            )

    def _abort_multipart_best_effort(self, key: str, upload_id: str) -> None:
        with contextlib.suppress(Exception):
            self._client.abort_multipart_upload(Bucket=self._bucket, Key=key, UploadId=upload_id)

    def _upload_multipart_verified(
        self,
        local_path: Path,
        key: str,
        *,
        content_type: str,
        sha256_hex: str,
        sha256_b64: str,
        byte_size: int,
        immutable: bool,
    ) -> None:
        """Create-only multipart upload with per-part SHA-256 and CompleteMultipartUpload IfNoneMatch."""
        created = self._client.create_multipart_upload(
            Bucket=self._bucket,
            Key=key,
            ContentType=content_type,
            Metadata={"sha256": sha256_hex},
            ChecksumAlgorithm="SHA256",
        )
        upload_id = str(created["UploadId"])
        completed_parts: list[dict[str, Any]] = []
        part_raw_digests: list[bytes] = []

        try:
            part_number = 1
            with local_path.open("rb") as fh:
                while chunk := fh.read(self._multipart_part_size):
                    part_raw = hashlib.sha256(chunk).digest()
                    part_b64 = base64.b64encode(part_raw).decode("ascii")
                    part_resp = self._client.upload_part(
                        Bucket=self._bucket,
                        Key=key,
                        UploadId=upload_id,
                        PartNumber=part_number,
                        Body=chunk,
                        ChecksumAlgorithm="SHA256",
                        ChecksumSHA256=part_b64,
                    )
                    completed_parts.append(
                        {
                            "ETag": str(part_resp["ETag"]),
                            "PartNumber": part_number,
                            "ChecksumSHA256": part_b64,
                        }
                    )
                    part_raw_digests.append(part_raw)
                    part_number += 1

            complete_kwargs: dict[str, Any] = {
                "Bucket": self._bucket,
                "Key": key,
                "UploadId": upload_id,
                "MultipartUpload": {"Parts": completed_parts},
            }
            if immutable:
                complete_kwargs["IfNoneMatch"] = "*"

            self._client.complete_multipart_upload(**complete_kwargs)
        except ClientError as exc:
            self._abort_multipart_best_effort(key, upload_id)
            code, status = _client_error_status(exc)
            if immutable and (status == 412 or code in {"PreconditionFailed", "412"}):
                expected = {sha256_b64}
                if part_raw_digests:
                    composite_raw = hashlib.sha256(b"".join(part_raw_digests)).digest()
                    expected.add(
                        f"{base64.b64encode(composite_raw).decode('ascii')}-{len(part_raw_digests)}"
                    )
                self._verify_existing_object(
                    key,
                    expected_checksums_b64=expected,
                    expected_byte_size=byte_size,
                )
            else:
                raise
        except Exception:
            self._abort_multipart_best_effort(key, upload_id)
            raise

    def upload_file_verified(
        self,
        local_path: Path,
        object_key: str,
        *,
        content_type: str = "application/octet-stream",
        immutable: bool = True,
    ) -> ArtifactRef:
        key = validate_object_key(object_key)
        if not local_path.is_file():
            msg = f"Cannot upload missing file: {local_path}"
            raise FileNotFoundError(msg)

        sha256_hex, sha256_b64 = _compute_sha256_pair(local_path)
        byte_size = local_path.stat().st_size

        if byte_size <= self._single_put_max_bytes:
            try:
                with local_path.open("rb") as fh:
                    put_kwargs: dict[str, Any] = {
                        "Bucket": self._bucket,
                        "Key": key,
                        "Body": fh,
                        "ContentType": content_type,
                        "Metadata": {"sha256": sha256_hex},
                        "ChecksumAlgorithm": "SHA256",
                        "ChecksumSHA256": sha256_b64,
                    }
                    if immutable:
                        put_kwargs["IfNoneMatch"] = "*"
                    self._client.put_object(**put_kwargs)
            except ClientError as exc:
                code, status = _client_error_status(exc)
                if immutable and (status == 412 or code in {"PreconditionFailed", "412"}):
                    self._verify_existing_object(
                        key,
                        expected_checksums_b64={sha256_b64},
                        expected_byte_size=byte_size,
                    )
                else:
                    raise
        else:
            self._upload_multipart_verified(
                local_path,
                key,
                content_type=content_type,
                sha256_hex=sha256_hex,
                sha256_b64=sha256_b64,
                byte_size=byte_size,
                immutable=immutable,
            )

        return ArtifactRef(
            bucket=self._bucket,
            object_key=key,
            storage_uri=f"s3://{self._bucket}/{key}",
            sha256_hash=sha256_hex,
            byte_size=byte_size,
            content_type=content_type,
        )

    def _download_atomic(
        self,
        object_key: str,
        destination_path: Path,
        *,
        expected_sha256: str | None,
    ) -> Path:
        key = validate_object_key(object_key)
        normalized_expected = (
            validate_sha256_hex(expected_sha256) if expected_sha256 is not None else None
        )
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = destination_path.with_name(
            f".{destination_path.name}.{uuid.uuid4().hex[:12]}.tmp"
        )

        try:
            self._client.download_file(self._bucket, key, str(tmp_path))
            if normalized_expected is not None:
                actual_hash = compute_sha256(tmp_path)
                if not hmac.compare_digest(actual_hash, normalized_expected):
                    msg = f"SHA-256 verification failed for s3://{self._bucket}/{key}"
                    raise SecurityViolationError(
                        msg,
                        context={"expected": normalized_expected, "actual": actual_hash},
                    )
            _fsync_file(tmp_path)
            tmp_path.replace(destination_path)
            _fsync_directory_best_effort(destination_path.parent)
        finally:
            tmp_path.unlink(missing_ok=True)

        return destination_path

    def download_file_verified(
        self,
        object_key: str,
        destination_path: Path,
        *,
        expected_sha256: str,
    ) -> Path:
        return self._download_atomic(object_key, destination_path, expected_sha256=expected_sha256)

    def download_file_unverified(
        self,
        object_key: str,
        destination_path: Path,
    ) -> Path:
        return self._download_atomic(object_key, destination_path, expected_sha256=None)

    def exists(self, object_key: str) -> bool:
        key = validate_object_key(object_key)
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            code, status = _client_error_status(exc)
            if status == 404 or code in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise
        return True

    def list_object_keys(self, prefix: str = "") -> list[str]:
        clean_prefix = prefix.lstrip("/")
        if ".." in clean_prefix.split("/") or "\\" in clean_prefix:
            msg = f"Unsafe prefix rejected in list_object_keys: '{prefix}'"
            raise SecurityViolationError(msg)

        keys: list[str] = []
        continuation_token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self._bucket, "Prefix": clean_prefix}
            if continuation_token is not None:
                kwargs["ContinuationToken"] = continuation_token
            resp = self._client.list_objects_v2(**kwargs)
            for item in resp.get("Contents", []):
                key = str(item.get("Key", "")).strip()
                if key:
                    keys.append(key)
            if not resp.get("IsTruncated"):
                break
            next_token = resp.get("NextContinuationToken")
            if not next_token:
                break
            continuation_token = str(next_token)
        return sorted(keys)

    def delete_object(self, object_key: str) -> None:
        key = validate_object_key(object_key)
        self._client.delete_object(Bucket=self._bucket, Key=key)

    def generate_presigned_url(self, object_key: str, *, expires_in_seconds: int = 900) -> str:
        key = validate_object_key(object_key)
        if expires_in_seconds < 1 or expires_in_seconds > MAX_PRESIGNED_URL_TTL_SECONDS:
            msg = f"expires_in_seconds must be between 1 and {MAX_PRESIGNED_URL_TTL_SECONDS}."
            raise ValueError(msg)
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": key},
            ExpiresIn=expires_in_seconds,
        )
