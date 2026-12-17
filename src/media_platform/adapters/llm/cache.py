"""Deterministic file-backed LLM response cache for zero-cost local iteration."""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from pathlib import Path
from typing import Any

from media_platform.core.config import safe_resolve_path
from media_platform.ports.storage import validate_sha256_hex


def _fsync_directory_best_effort(dir_path: Path) -> None:
    """Flush directory entry metadata on POSIX hosts (no-op on Windows)."""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        fd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class FileLLMCache:
    """Content-addressed JSON response cache stored strictly inside `cache_dir`."""

    def __init__(self, cache_dir: Path) -> None:
        self._cache_dir = cache_dir.resolve()
        self._cache_dir.mkdir(parents=True, exist_ok=True)

    def _entry_path(self, cache_key: str) -> Path:
        digest = validate_sha256_hex(cache_key)
        return safe_resolve_path(self._cache_dir, f"{digest[:2]}/{digest}.json")

    def get(self, cache_key: str) -> dict[str, Any] | None:
        path = self._entry_path(cache_key)
        if not path.is_file():
            return None
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return loaded if isinstance(loaded, dict) else None

    def put(self, cache_key: str, payload: dict[str, Any]) -> Path:
        path = self._entry_path(cache_key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:12]}.tmp")
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
        try:
            with tmp.open("wb") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            tmp.replace(path)
            _fsync_directory_best_effort(path.parent)
        finally:
            tmp.unlink(missing_ok=True)
        return path
