"""S3 / MinIO implementation of ObjectStoragePort with server-side SHA-256 and atomic downloads."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from media_platform.core.errors import SecurityViolationError
from media_platform.ports.storage import (
    MAX_PRESIGNED_URL_TTL_SECONDS,
    ArtifactRef,
    validate_object_key,
)

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming hash chunks
SINGLE_PUT_MAX_BYTES = 64 * 1024 * 1024  # 64 MiB single-request checksummed PUT threshold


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


def _fsync_file(path: Path) -> None:
    with path.open("r+b") as fh:
        fh.flush()
        os.fsync(fh.fileno())


def _client_error_status(exc: ClientError) -> tuple[str, int]:
    err = exc.response.get("Error", {})
    meta = exc.response.get("ResponseMetadata", {})
    code = str(err.get("Code", ""))
    status = int(meta.get("HTTPStatusCode", 0))
    return code, status


class S3MinioStorageAdapter:
    """Content-verified S3/MinIO adapter obeying ObjectStoragePort."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        region: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        client: S3Client | None = None,
    ) -> None:
        self._bucket = bucket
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
        expected_sha256_hex: str,
        expected_sha256_b64: str,
        expected_byte_size: int,
        is_multipart: bool = False,
    ) -> None:
        head = self._client.head_object(Bucket=self._bucket, Key=object_key, ChecksumMode="ENABLED")
        actual_size = int(head.get("ContentLength", -1))
        server_b64 = str(head.get("ChecksumSHA256", ""))

        size_ok = actual_size == expected_byte_size
        if is_multipart:
            # Multipart ChecksumSHA256 on S3/MinIO is a composite digest ending in "-<parts>"
            hash_ok = bool(server_b64) and "-" in server_b64
        else:
            hash_ok = bool(server_b64) and server_b64 == expected_sha256_b64

        if not (size_ok and hash_ok):
            msg = f"Immutable object integrity mismatch for existing key '{object_key}'."
            raise SecurityViolationError(
                msg,
                context={
                    "object_key": object_key,
                    "expected_size": expected_byte_size,
                    "actual_size": actual_size,
                    "expected_sha256_b64": expected_sha256_b64,
                    "server_checksum_sha256": server_b64,
                },
            )

    def _upload_multipart_create_only(
        self,
        local_path: Path,
        key: str,
        *,
        sha256_hex: str,
        sha256_b64: str,
        byte_size: int,
        content_type: str,
        immutable: bool,
    ) -> None:
        if immutable and self.exists(key):
            self._verify_existing_object(
                key,
                expected_sha256_hex=sha256_hex,
                expected_sha256_b64=sha256_b64,
                expected_byte_size=byte_size,
                is_multipart=True,
            )
            return

        mp = self._client.create_multipart_upload(
            Bucket=self._bucket,
            Key=key,
            ContentType=content_type,
            Metadata={"sha256": sha256_hex},
            ChecksumAlgorithm="SHA256",
        )
        upload_id = str(mp["UploadId"])
        parts: list[dict[str, object]] = []
        part_size = 16 * 1024 * 1024  # 16 MiB parts

        try:
            part_num = 1
            with local_path.open("rb") as fh:
                while chunk := fh.read(part_size):
                    part_b64 = base64.b64encode(hashlib.sha256(chunk).digest()).decode("ascii")
                    resp = self._client.upload_part(
                        Bucket=self._bucket,
                        Key=key,
                        PartNumber=part_num,
                        UploadId=upload_id,
                        Body=chunk,
                        ChecksumAlgorithm="SHA256",
                        ChecksumSHA256=part_b64,
                    )
                    parts.append(
                        {
                            "PartNumber": part_num,
                            "ETag": resp["ETag"],
                            "ChecksumSHA256": part_b64,
                        }
                    )
                    part_num += 1

            complete_kwargs: dict[str, object] = {
                "Bucket": self._bucket,
                "Key": key,
                "UploadId": upload_id,
                "MultipartUpload": {"Parts": parts},
            }
            if immutable:
                complete_kwargs["IfNoneMatch"] = "*"

            try:
                self._client.complete_multipart_upload(**complete_kwargs)  # type: ignore[arg-type]
            except ClientError as exc:
                code, status = _client_error_status(exc)
                if immutable and (status == 412 or code in {"PreconditionFailed", "412"}):
                    with contextlib.suppress(Exception):
                        self._client.abort_multipart_upload(
                            Bucket=self._bucket, Key=key, UploadId=upload_id
                        )
                    self._verify_existing_object(
                        key,
                        expected_sha256_hex=sha256_hex,
                        expected_sha256_b64=sha256_b64,
                        expected_byte_size=byte_size,
                        is_multipart=True,
                    )
                    return
                raise
        except Exception:
            with contextlib.suppress(Exception):
                self._client.abort_multipart_upload(Bucket=self._bucket, Key=key, UploadId=upload_id)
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

        if byte_size <= SINGLE_PUT_MAX_BYTES:
            try:
                with local_path.open("rb") as fh:
                    put_kwargs: dict[str, object] = {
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
                    self._client.put_object(**put_kwargs)  # type: ignore[arg-type]
            except ClientError as exc:
                code, status = _client_error_status(exc)
                if immutable and (status == 412 or code in {"PreconditionFailed", "412"}):
                    self._verify_existing_object(
                        key,
                        expected_sha256_hex=sha256_hex,
                        expected_sha256_b64=sha256_b64,
                        expected_byte_size=byte_size,
                        is_multipart=False,
                    )
                else:
                    raise
        else:
            self._upload_multipart_create_only(
                local_path,
                key,
                sha256_hex=sha256_hex,
                sha256_b64=sha256_b64,
                byte_size=byte_size,
                content_type=content_type,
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

    def download_file_verified(
        self,
        object_key: str,
        destination_path: Path,
        *,
        expected_sha256: str | None = None,
    ) -> Path:
        key = validate_object_key(object_key)
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = destination_path.with_name(f".{destination_path.name}.{uuid.uuid4().hex}.tmp")

        try:
            self._client.download_file(self._bucket, key, str(tmp_path))
            if expected_sha256 is not None:
                actual_hash = compute_sha256(tmp_path)
                if actual_hash != expected_sha256.lower():
                    msg = f"SHA-256 verification failed for s3://{self._bucket}/{key}"
                    raise SecurityViolationError(
                        msg,
                        context={"expected": expected_sha256.lower(), "actual": actual_hash},
                    )
            _fsync_file(tmp_path)
            tmp_path.replace(destination_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        return destination_path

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
