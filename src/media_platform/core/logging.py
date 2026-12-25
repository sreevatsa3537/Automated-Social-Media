"""Structured logging configuration using structlog with recursive secret redaction."""

from __future__ import annotations

import logging
import re
import sys
import uuid
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from typing import Any

import structlog
from pydantic import SecretStr

SENSITIVE_KEY_TOKENS = (
    "secret",
    "password",
    "passwd",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "private_key",
    "signing_key",
)

NON_SENSITIVE_KEYS = frozenset(
    {
        "fencing_token",
        "submitted_token",
        "current_token",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "max_tokens",
    }
)

_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]+:)([^@\s]+)(@)")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9._~+/=-]+)")
_BASIC_AUTH_RE = re.compile(r"(?i)(Basic\s+)([A-Za-z0-9+/=]{8,})")
_HEADER_SECRET_RE = re.compile(r"(?i)((?:x-goog-api-key|x-api-key)\s*[:=]\s*)([^\s,'\";\]]+)")
_QUERY_SECRET_RE = re.compile(
    r"(?i)((?:X-Amz-Signature|X-Amz-Security-Token|X-Amz-Credential|"
    r"access_token|refresh_token|client_secret|api_key|token|sig|key)=)([^&\s'\"]+)"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(\b(?:password|passwd|secret|client_secret|signing_key|approval_signing_key|"
    r"worker_token|bearer_token|private_key|s3_secret_access_key|token_hash)\s*[:=]\s*)"
    r"([^&\s,'\";\]]+)"
)
_SCRYPT_HASH_RE = re.compile(r"\bscrypt\$\d+\$\d+\$\d+\$[0-9a-fA-F]+\$[0-9a-fA-F]+\b")
_KNOWN_API_KEY_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,}|ya29\.[A-Za-z0-9._-]{16,})\b"
)

REDACTED = "***REDACTED***"
_CYCLE_SENTINEL = "<circular-reference>"


def redact_text(text: str) -> str:
    """Scrub URL passwords, Bearer/Basic/API headers, inline secret pairs, and hashes."""
    scrubbed = _URL_CREDENTIALS_RE.sub(rf"\1{REDACTED}\3", text)
    scrubbed = _BEARER_RE.sub(rf"\1{REDACTED}", scrubbed)
    scrubbed = _BASIC_AUTH_RE.sub(rf"\1{REDACTED}", scrubbed)
    scrubbed = _HEADER_SECRET_RE.sub(rf"\1{REDACTED}", scrubbed)
    scrubbed = _QUERY_SECRET_RE.sub(rf"\1{REDACTED}", scrubbed)
    scrubbed = _KV_SECRET_RE.sub(rf"\1{REDACTED}", scrubbed)
    scrubbed = _SCRYPT_HASH_RE.sub(REDACTED, scrubbed)
    return _KNOWN_API_KEY_RE.sub(REDACTED, scrubbed)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in NON_SENSITIVE_KEYS:
        return False
    return any(tok in lowered for tok in SENSITIVE_KEY_TOKENS)


def _redact_exception(exc: BaseException, seen: set[int] | None = None) -> str:
    visited = set() if seen is None else seen
    exc_id = id(exc)
    if exc_id in visited:
        return _CYCLE_SENTINEL
    visited.add(exc_id)
    summary = f"{type(exc).__name__}: {redact_text(str(exc))}"
    if exc.__cause__ is not None:
        summary = f"{summary} (caused by {_redact_exception(exc.__cause__, visited)})"
    return summary


def _redact_value(value: Any, seen: set[int] | None = None) -> Any:
    if isinstance(value, SecretStr):
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, BaseException):
        return _redact_exception(value)

    visited = set() if seen is None else seen
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        obj_id = id(value)
        if obj_id in visited:
            return _CYCLE_SENTINEL
        visited.add(obj_id)
        try:
            if isinstance(value, dict):
                return {
                    k: (
                        REDACTED
                        if isinstance(k, str) and _is_sensitive_key(k)
                        else _redact_value(v, visited)
                    )
                    for k, v in value.items()
                }
            if isinstance(value, list):
                return [_redact_value(item, visited) for item in value]
            if isinstance(value, tuple):
                return tuple(_redact_value(item, visited) for item in value)
            if isinstance(value, frozenset):
                return frozenset(_redact_value(item, visited) for item in value)
            return {_redact_value(item, visited) for item in value}
        finally:
            visited.discard(obj_id)

    return redact_text(str(value))


def _redact_secrets(
    _: Any,
    __: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Recursively redact SecretStr, sensitive keys, URL passwords, objects, and tracebacks."""
    for key, value in list(event_dict.items()):
        if _is_sensitive_key(key):
            event_dict[key] = REDACTED
        else:
            event_dict[key] = _redact_value(value)
    return event_dict


@contextmanager
def bind_log_context(**kwargs: Any) -> Iterator[None]:
    """Temporarily bind correlation identifiers into structlog contextvars for nested logs.

    `None` values are skipped and `uuid.UUID` values are serialized to canonical strings.
    All bound fields still pass through `_redact_secrets` before emission.
    """
    bound: dict[str, Any] = {
        key: str(val) if isinstance(val, uuid.UUID) else val
        for key, val in kwargs.items()
        if val is not None
    }
    with structlog.contextvars.bound_contextvars(**bound):
        yield


def configure_logging(*, log_level: str = "INFO", log_format: str = "console") -> None:
    """Configure stdlib + structlog pipeline for interactive dev or JSON worker logs."""
    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level, force=True)

    # IMPORTANT: _redact_secrets runs AFTER format_exc_info so exception tracebacks are scrubbed too.
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _redact_secrets,
    ]

    renderer: structlog.types.Processor = (
        structlog.processors.JSONRenderer()
        if log_format == "json"
        else structlog.dev.ConsoleRenderer(colors=True)
    )

    structlog.configure(
        processors=[*shared_processors, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Return a bound structlog logger."""
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger
