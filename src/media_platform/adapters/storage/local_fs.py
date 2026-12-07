"""Local filesystem ObjectStoragePort adapter for single-laptop dev without Docker/MinIO."""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

from media_platform.adapters.storage.s3_minio import compute_sha256
from media_platform.core.config import safe_resolve_path
from media_platform.core.errors import SecurityViolationError
from media_platform.ports.storage import (
    MAX_PRESIGNED_URL_TTL_SECONDS,
    ArtifactRef,
    validate_object_key,
)


def _long_path(path: Path) -> Path:
    """Return a Path prefixed with \\\\?\\ on Windows when near MAX_PATH to avoid WinError 3/206."""
    resolved = path.resolve()
    raw = str(resolved)
    if os.name == "nt" and not raw.startswith("\\\\?\\") and len(raw) >= 220:
        return Path(f"\\\\?\\{raw}")
    return resolved


def _stream_copy_bytes(src: Path, dst: Path) -> None:
    """Stream raw file bytes in chunks without metadata Win32 CopyFile2 path issues."""
    dst_long = _long_path(dst)
    with src.open("rb") as in_fh, dst_long.open("wb") as out_fh:
        shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
        out_fh.flush()
        os.fsync(out_fh.fileno())


class LocalObjectStorageAdapter:
    """Atomic, SHA-256 verified local-directory adapter obeying ObjectStoragePort (dev-only)."""

    def __init__(self, *, root_dir: Path, bucket: str = "local-dev") -> None:
        self._root_dir = root_dir.resolve()
        self._bucket = bucket

    def ensure_bucket(self) -> None:
        self._root_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_object_path(self, object_key: str) -> Path:
        key = validate_object_key(object_key)
        return safe_resolve_path(self._root_dir, key)

    def upload_file_verified(
        self,
        local_path: Path,
        object_key: str,
        *,
        content_type: str = "application/octet-stream",
        immutable: bool = True,
    ) -> ArtifactRef:
        if not local_path.is_file():
            msg = f"Cannot upload missing file: {local_path}"
            raise FileNotFoundError(msg)

        key = validate_object_key(object_key)
        dest = self._resolve_object_path(key)
        sha256_hash = compute_sha256(local_path)
        byte_size = local_path.stat().st_size

        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:12]}.tmp")
        try:
            _stream_copy_bytes(local_path, tmp_path)
            if compute_sha256(tmp_path) != sha256_hash:
                msg = f"Local upload copy integrity check failed for '{key}'."
                raise SecurityViolationError(msg)

            if immutable:
                try:
                    os.link(str(_long_path(tmp_path)), str(_long_path(dest)))
                except FileExistsError as exc:
                    existing_hash = compute_sha256(dest)
                    if existing_hash != sha256_hash:
                        msg = f"Immutable object integrity mismatch for existing local key '{key}'."
                        raise SecurityViolationError(
                            msg,
                            context={"expected": sha256_hash, "actual": existing_hash},
                        ) from exc
            else:
                _long_path(tmp_path).replace(_long_path(dest))
        finally:
            tmp_path.unlink(missing_ok=True)

        return ArtifactRef(
            bucket=self._bucket,
            object_key=key,
            storage_uri=dest.as_uri(),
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
        src = self._resolve_object_path(object_key)
        if not src.is_file():
            msg = f"Object not found in local storage: {object_key}"
            raise FileNotFoundError(msg)

        destination_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = destination_path.with_name(f".{destination_path.name}.{uuid.uuid4().hex[:12]}.tmp")
        try:
            _stream_copy_bytes(src, tmp_path)
            if expected_sha256 is not None:
                actual_hash = compute_sha256(tmp_path)
                if actual_hash != expected_sha256.lower():
                    msg = f"SHA-256 verification failed for local://{self._bucket}/{object_key}"
                    raise SecurityViolationError(
                        msg,
                        context={"expected": expected_sha256.lower(), "actual": actual_hash},
                    )
            _long_path(tmp_path).replace(_long_path(destination_path))
        finally:
            tmp_path.unlink(missing_ok=True)

        return destination_path

    def exists(self, object_key: str) -> bool:
        return self._resolve_object_path(object_key).is_file()

    def delete_object(self, object_key: str) -> None:
        self._resolve_object_path(object_key).unlink(missing_ok=True)

    def generate_presigned_url(self, object_key: str, *, expires_in_seconds: int = 900) -> str:
        if expires_in_seconds < 1 or expires_in_seconds > MAX_PRESIGNED_URL_TTL_SECONDS:
            msg = f"expires_in_seconds must be between 1 and {MAX_PRESIGNED_URL_TTL_SECONDS}."
            raise ValueError(msg)
        return self._resolve_object_path(object_key).as_uri()
