"""Object storage port contract for content-addressed media artifacts."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field


class ArtifactRef(BaseModel):
    """Immutable reference to an uploaded, SHA-256 verified artifact."""

    model_config = ConfigDict(frozen=True)

    bucket: str
    object_key: str
    storage_uri: str
    sha256_hash: str = Field(min_length=64, max_length=64)
    byte_size: int = Field(ge=0)
    content_type: str


class ObjectStoragePort(Protocol):
    """Port interface implemented by local MinIO or cloud S3/R2 storage adapters."""

    def upload_file_verified(
        self,
        local_path: Path,
        object_key: str,
        *,
        content_type: str = "application/octet-stream",
    ) -> ArtifactRef:
        """Compute local SHA-256, upload to object storage, and return verified ArtifactRef."""
        ...

    def download_file_verified(
        self,
        object_key: str,
        destination_path: Path,
        *,
        expected_sha256: str | None = None,
    ) -> Path:
        """Download object to destination_path and raise SecurityViolationError on hash mismatch."""
        ...

    def generate_presigned_url(self, object_key: str, *, expires_in_seconds: int = 900) -> str:
        """Return a time-limited HTTPS/HTTP URL for human review or platform ingestion."""
        ...
