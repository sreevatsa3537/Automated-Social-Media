"""S3 / MinIO implementation of ObjectStoragePort with SHA-256 verification."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config as BotoConfig

from media_platform.core.errors import SecurityViolationError
from media_platform.ports.storage import ArtifactRef

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming hash chunks


def compute_sha256(file_path: Path) -> str:
    """Stream-compute SHA-256 hex digest without loading large MP4/WAV files into RAM."""
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        while chunk := fh.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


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
    ) -> None:
        self._bucket = bucket
        self._client: S3Client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=BotoConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
        )

    def upload_file_verified(
        self,
        local_path: Path,
        object_key: str,
        *,
        content_type: str = "application/octet-stream",
    ) -> ArtifactRef:
        if not local_path.is_file():
            msg = f"Cannot upload missing file: {local_path}"
            raise FileNotFoundError(msg)

        sha256_hash = compute_sha256(local_path)
        byte_size = local_path.stat().st_size

        self._client.upload_file(
            Filename=str(local_path),
            Bucket=self._bucket,
            Key=object_key,
            ExtraArgs={
                "ContentType": content_type,
                "Metadata": {"sha256": sha256_hash},
            },
        )

        return ArtifactRef(
            bucket=self._bucket,
            object_key=object_key,
            storage_uri=f"s3://{self._bucket}/{object_key}",
            sha256_hash=sha256_hash,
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
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        self._client.download_file(self._bucket, object_key, str(destination_path))

        if expected_sha256 is not None:
            actual_hash = compute_sha256(destination_path)
            if actual_hash != expected_sha256:
                destination_path.unlink(missing_ok=True)
                msg = f"SHA-256 verification failed for s3://{self._bucket}/{object_key}"
                raise SecurityViolationError(
                    msg,
                    context={"expected": expected_sha256, "actual": actual_hash},
                )
        return destination_path

    def generate_presigned_url(self, object_key: str, *, expires_in_seconds: int = 900) -> str:
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": object_key},
            ExpiresIn=expires_in_seconds,
        )
