"""Object storage port contract and key validation for content-addressed media artifacts."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from media_platform.core.errors import SecurityViolationError

MAX_PRESIGNED_URL_TTL_SECONDS = 3600

_OBJECT_KEY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,511}$")
_ARTIFACT_TYPE_RE = re.compile(r"^[a-z0-9_-]{1,48}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_EXT_RE = re.compile(r"^[a-z0-9]{1,16}$")


def validate_sha256_hex(digest: str) -> str:
    """Validate and normalize a 64-character lowercase SHA-256 hex digest."""
    normalized = digest.strip().lower()
    if not _SHA256_HEX_RE.match(normalized):
        msg = "Invalid SHA-256 hex digest: expected exactly 64 hexadecimal characters."
        raise SecurityViolationError(msg)
    return normalized


def validate_object_key(object_key: str) -> str:
    """Validate an object key, rejecting traversal, dot segments, backslashes, and control chars."""
    segments = object_key.split("/") if object_key else []
    if (
        not object_key
        or "\\" in object_key
        or ".." in segments
        or "." in segments
        or "//" in object_key
        or object_key.endswith("/")
        or not _OBJECT_KEY_RE.match(object_key)
    ):
        msg = f"Unsafe or malformed object key rejected: '{object_key}'"
        raise SecurityViolationError(msg, context={"object_key": object_key})
    return object_key


def build_content_addressed_key(
    *,
    workspace_id: uuid.UUID,
    artifact_type: str,
    sha256_hash: str,
    extension: str,
) -> str:
    """Build a workspace-scoped, immutable content-addressed object key."""
    norm_type = artifact_type.strip().lower()
    norm_hash = validate_sha256_hex(sha256_hash)
    norm_ext = extension.strip().lstrip(".").lower()

    if not _ARTIFACT_TYPE_RE.match(norm_type):
        msg = f"Invalid artifact_type for object key: '{artifact_type}'"
        raise SecurityViolationError(msg)
    if not _EXT_RE.match(norm_ext):
        msg = f"Invalid file extension for object key: '{extension}'"
        raise SecurityViolationError(msg)

    key = f"workspaces/{workspace_id}/artifacts/{norm_type}/{norm_hash[:2]}/{norm_hash}.{norm_ext}"
    return validate_object_key(key)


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
    """Port interface implemented by MinIO/S3/R2 or local-dev filesystem storage adapters."""

    def ensure_bucket(self) -> None:
        """Ensure backing bucket/root exists."""
        ...

    def upload_file_verified(
        self,
        local_path: Path,
        object_key: str,
        *,
        content_type: str = "application/octet-stream",
        immutable: bool = True,
    ) -> ArtifactRef:
        """Compute local SHA-256, upload with create-only integrity checks, and return ArtifactRef."""
        ...

    def download_file_verified(
        self,
        object_key: str,
        destination_path: Path,
        *,
        expected_sha256: str,
    ) -> Path:
        """Atomically download object and verify required SHA-256 before promoting destination_path."""
        ...

    def download_file_unverified(
        self,
        object_key: str,
        destination_path: Path,
    ) -> Path:
        """Explicitly download object atomically without hash verification."""
        ...

    def exists(self, object_key: str) -> bool:
        """Return True if object_key exists in storage."""
        ...

    def list_object_keys(self, prefix: str = "") -> list[str]:
        """List stored object keys matching an optional prefix (used by retention GC)."""
        ...

    def delete_object(self, object_key: str) -> None:
        """Delete an object (used by retention/garbage collection policies)."""
        ...

    def generate_presigned_url(self, object_key: str, *, expires_in_seconds: int = 900) -> str:
        """Return a time-limited URL bounded by MAX_PRESIGNED_URL_TTL_SECONDS."""
        ...
