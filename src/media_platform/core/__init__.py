"""Core configuration, structured logging, constants, and domain exception hierarchy."""

from media_platform.core.config import (
    MIN_SIGNING_KEY_LENGTH,
    DatabaseSettings,
    PlatformSettings,
    get_settings,
    safe_resolve_path,
)
from media_platform.core.constants import (
    MAX_FILM_DURATION_FLOAT,
    MAX_FILM_DURATION_SEC,
)
from media_platform.core.errors import (
    BudgetEnforcementError,
    PlatformError,
    QuotaExceededError,
    SecurityViolationError,
    TransientProviderError,
    ValidationGateError,
)
from media_platform.core.logging import bind_log_context, configure_logging, get_logger, redact_text

__all__ = [
    "MAX_FILM_DURATION_FLOAT",
    "MAX_FILM_DURATION_SEC",
    "MIN_SIGNING_KEY_LENGTH",
    "BudgetEnforcementError",
    "DatabaseSettings",
    "PlatformError",
    "PlatformSettings",
    "QuotaExceededError",
    "SecurityViolationError",
    "TransientProviderError",
    "ValidationGateError",
    "bind_log_context",
    "configure_logging",
    "get_logger",
    "get_settings",
    "redact_text",
    "safe_resolve_path",
]
