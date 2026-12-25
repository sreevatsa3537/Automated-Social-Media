"""Local filesystem ObjectStoragePort adapter for single-laptop dev without Docker/MinIO."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from media_platform.adapters.storage.s3_minio import compute_sha256
from media_platform.core.config import MIN_SIGNING_KEY_LENGTH, safe_resolve_path
from media_platform.core.errors import SecurityViolationError
from media_platform.ports.storage import (
    MAX_PRESIGNED_URL_TTL_SECONDS,
    ArtifactRef,
    validate_object_key,
    validate_sha256_hex,
)


def _long_path(path: Path) -> Path:
    """Prefix Windows paths with \\\\?\\ when near MAX_PATH to avoid WinError 3/206."""
    resolved = path.resolve()
    raw = str(resolved)
    if os.name == "nt" and not raw.startswith("\\\\?\\") and len(raw) >= 220:
        return Path(f"\\\\?\\{raw}")
    return resolved


def _fsync_directory_best_effort(dir_path: Path) -> None:
    """Flush directory metadata on POSIX filesystems after atomic rename/hardlink."""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        fd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _stream_copy_bytes(src: Path, dst: Path) -> None:
    """Stream raw bytes with fsync, avoiding Win32 CopyFile2 MAX_PATH errors."""
    dst_long = _long_path(dst)
    with _long_path(src).open("rb") as in_fh, dst_long.open("wb") as out_fh:
        shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
        out_fh.flush()
        os.fsync(out_fh.fileno())


def _reject_symlink_chain(root_dir: Path, relative_key: str) -> None:
    """Reject any symlink component inside root_dir (even intra-root symlinks)."""
    current = root_dir
    for part in Path(relative_key).parts:
        current = current / part
        if current.is_symlink():
            msg = f"Symlink target rejected in local object storage: '{relative_key}'"
            raise SecurityViolationError(msg, context={"object_key": relative_key})


class LocalObjectStorageAdapter:
    """Atomic, create-only, SHA-256 verified local-directory adapter obeying ObjectStoragePort."""

    def __init__(
        self,
        *,
        root_dir: Path,
        bucket: str = "local-dev",
        base_http_url: str | None = None,
        url_signing_key: str | None = None,
    ) -> None:
        self._root_dir = root_dir.resolve()
        self._bucket = bucket
        self._base_http_url = base_http_url.rstrip("/") if base_http_url else None
        if url_signing_key is not None:
            cleaned = url_signing_key.strip()
            if len(cleaned) < MIN_SIGNING_KEY_LENGTH or cleaned != url_signing_key:
                msg = (
                    f"LocalObjectStorageAdapter url_signing_key must be >= {MIN_SIGNING_KEY_LENGTH} "
                    "characters with no edge whitespace."
                )
                raise SecurityViolationError(msg)
        self._url_signing_key = url_signing_key

    def ensure_bucket(self) -> None:
        self._root_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_object_path(self, object_key: str) -> Path:
        key = validate_object_key(object_key)
        _reject_symlink_chain(self._root_dir, key)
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
            if not hmac.compare_digest(compute_sha256(_long_path(tmp_path)), sha256_hash):
                msg = f"Local upload copy integrity check failed for '{key}'."
                raise SecurityViolationError(msg)

            if immutable:
                try:
                    _long_path(dest).hardlink_to(_long_path(tmp_path))
                except FileExistsError as exc:
                    if dest.is_symlink():
                        msg = f"Symlink collision blocked for local key '{key}'."
                        raise SecurityViolationError(msg) from exc
                    existing_hash = compute_sha256(_long_path(dest))
                    if not hmac.compare_digest(existing_hash, sha256_hash):
                        msg = f"Immutable object integrity mismatch for existing local key '{key}'."
                        raise SecurityViolationError(
                            msg,
                            context={"expected": sha256_hash, "actual": existing_hash},
                        ) from exc
                else:
                    _fsync_directory_best_effort(dest.parent)
            else:
                _long_path(tmp_path).replace(_long_path(dest))
                _fsync_directory_best_effort(dest.parent)
        finally:
            _long_path(tmp_path).unlink(missing_ok=True)

        return ArtifactRef(
            bucket=self._bucket,
            object_key=key,
            storage_uri=dest.as_uri(),
            sha256_hash=sha256_hash,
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
        src = self._resolve_object_path(object_key)
        if not _long_path(src).is_file():
            msg = f"Object not found in local storage: {object_key}"
            raise FileNotFoundError(msg)

        normalized_expected = (
            validate_sha256_hex(expected_sha256) if expected_sha256 is not None else None
        )
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = destination_path.with_name(
            f".{destination_path.name}.{uuid.uuid4().hex[:12]}.tmp"
        )
        try:
            _stream_copy_bytes(src, tmp_path)
            if normalized_expected is not None:
                actual_hash = compute_sha256(_long_path(tmp_path))
                if not hmac.compare_digest(actual_hash, normalized_expected):
                    msg = f"SHA-256 verification failed for local://{self._bucket}/{object_key}"
                    raise SecurityViolationError(
                        msg,
                        context={"expected": normalized_expected, "actual": actual_hash},
                    )
            _long_path(tmp_path).replace(_long_path(destination_path))
            _fsync_directory_best_effort(destination_path.parent)
        finally:
            _long_path(tmp_path).unlink(missing_ok=True)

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
        return _long_path(self._resolve_object_path(object_key)).is_file()

    def list_object_keys(self, prefix: str = "") -> list[str]:
        if not self._root_dir.exists():
            return []
        clean_prefix = prefix.lstrip("/")
        if ".." in clean_prefix.split("/") or "\\" in clean_prefix:
            msg = f"Unsafe prefix rejected in list_object_keys: '{prefix}'"
            raise SecurityViolationError(msg)

        keys: list[str] = []
        for path in self._root_dir.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            if path.name.startswith(".") and path.name.endswith(".tmp"):
                continue
            rel = path.relative_to(self._root_dir).as_posix()
            if not clean_prefix or rel.startswith(clean_prefix):
                keys.append(rel)
        return sorted(keys)

    def delete_object(self, object_key: str) -> None:
        _long_path(self._resolve_object_path(object_key)).unlink(missing_ok=True)

    def generate_presigned_url(self, object_key: str, *, expires_in_seconds: int = 900) -> str:
        key = validate_object_key(object_key)
        if expires_in_seconds < 1 or expires_in_seconds > MAX_PRESIGNED_URL_TTL_SECONDS:
            msg = f"expires_in_seconds must be between 1 and {MAX_PRESIGNED_URL_TTL_SECONDS}."
            raise ValueError(msg)

        if self._base_http_url and self._url_signing_key:
            expires_at = int(time.time()) + expires_in_seconds
            payload = f"{key}:{expires_at}".encode()
            sig = hmac.new(
                self._url_signing_key.encode("utf-8"), payload, hashlib.sha256
            ).hexdigest()
            return f"{self._base_http_url}/{quote(key, safe='/')}?exp={expires_at}&sig={sig}"

        # CLI-only dev fallback; configure base_http_url + url_signing_key for browser review UI.
        return self._resolve_object_path(key).as_uri()

    def verify_presigned_url_signature(
        self,
        *,
        object_key: str,
        expires_at: int,
        signature: str,
        now_unix: int | None = None,
    ) -> bool:
        """Verify HMAC signature and expiry for local HTTP artifact preview URLs."""
        if not self._url_signing_key:
            return False
        try:
            key = validate_object_key(object_key)
        except SecurityViolationError:
            return False
        current = int(time.time()) if now_unix is None else now_unix
        if expires_at < current:
            return False
        expected = hmac.new(
            self._url_signing_key.encode("utf-8"),
            f"{key}:{expires_at}".encode(),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, signature.lower())
