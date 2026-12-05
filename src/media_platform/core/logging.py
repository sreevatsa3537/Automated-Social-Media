"""Structured logging configuration using structlog with contextvars and secret redaction."""

from __future__ import annotations

import logging
import sys
from collections.abc import MutableMapping
from typing import Any

import structlog
from pydantic import SecretStr

SENSITIVE_KEY_TOKENS = ("secret", "password", "token", "api_key", "authorization", "credential")


def _redact_secrets(
    _: Any,
    __: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Ensure SecretStr objects and sensitive keys are never emitted raw in logs."""
    for key, value in list(event_dict.items()):
        if isinstance(value, SecretStr) or any(tok in key.lower() for tok in SENSITIVE_KEY_TOKENS):
            event_dict[key] = "***REDACTED***"
    return event_dict


def configure_logging(*, log_level: str = "INFO", log_format: str = "console") -> None:
    """Configure stdlib + structlog pipeline for interactive dev or JSON worker logs."""
    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level, force=True)

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        _redact_secrets,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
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
