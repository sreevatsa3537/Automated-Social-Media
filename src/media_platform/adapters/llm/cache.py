"""Deterministic file-backed LLM response cache for zero-cost local iteration."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from media_platform.core.config import safe_resolve_path
from media_platform.ports.storage import validate_sha256_hex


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
        try:
            tmp.write_text(
                json.dumps(payload, sort_keys=True, ensure_ascii=True),
                encoding="utf-8",
            )
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        return path
