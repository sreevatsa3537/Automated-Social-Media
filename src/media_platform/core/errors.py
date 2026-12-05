"""Typed domain exception hierarchy distinguishing retryable vs. fatal failures."""

from __future__ import annotations

from typing import Any


class PlatformError(Exception):
    """Base exception for all media platform domain errors."""

    retryable: bool = False

    def __init__(self, message: str, *, context: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.context: dict[str, Any] = context or {}


class TransientProviderError(PlatformError):
    """Temporary external API timeout, 5xx response, or network glitch."""

    retryable = True


class QuotaExceededError(PlatformError):
    """Upstream provider or platform API rate limit / quota exhausted."""

    retryable = True


class BudgetEnforcementError(PlatformError):
    """Hard policy stop when paid inference is disabled or budget caps are exceeded."""

    retryable = False


class ValidationGateError(PlatformError):
    """Deterministic continuity, schema, or media technical QA failure."""

    retryable = False


class SecurityViolationError(PlatformError):
    """Cryptographic hash mismatch, path traversal, or authorization failure."""

    retryable = False
