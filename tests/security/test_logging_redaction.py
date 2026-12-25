"""Security tests verifying recursive secret redaction across logs, cycles, and tracebacks."""

from __future__ import annotations

import sys
from typing import Any

import pytest
import structlog
from pydantic import SecretStr

from media_platform.control.workers import generate_worker_token, hash_worker_token
from media_platform.core.logging import REDACTED, _redact_secrets, configure_logging


def test_redact_secrets_handles_nested_dicts_url_creds_and_preserves_fencing_token() -> None:
    event = {
        "event": "http_request_failed",
        "fencing_token": 42,
        "input_tokens": 1200,
        "output_tokens": 350,
        "api_key": "sk-live-abcdef1234567890",
        "db_secret": SecretStr("hidden-secret"),
        "nested": {
            "headers": {"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"},
            "raw_header_line": "x-goog-api-key: SecretHeaderValue12345",
            "url": (
                "https://minio.local/bucket/obj?X-Amz-Signature=deadbeef12345"
                "&X-Amz-Credential=minioadmin/2026"
            ),
        },
        "items": ["Authorization: Bearer abcdef12345", "AIzaSyD1234567890abcdefghijk"],
    }

    redacted = _redact_secrets(None, "error", event)

    assert redacted["fencing_token"] == 42
    assert redacted["input_tokens"] == 1200
    assert redacted["output_tokens"] == 350
    assert redacted["api_key"] == REDACTED
    assert redacted["db_secret"] == REDACTED
    assert redacted["nested"]["headers"]["Authorization"] == REDACTED
    assert "SecretHeaderValue12345" not in redacted["nested"]["raw_header_line"]
    assert "deadbeef12345" not in redacted["nested"]["url"]
    assert "minioadmin" not in redacted["nested"]["url"]
    assert "abcdef12345" not in redacted["items"][0]
    assert "AIzaSyD1234567890" not in redacted["items"][1]


def test_redact_secrets_survives_circular_references_without_recursion_error() -> None:
    cyclic: dict[str, Any] = {"safe": "ok", "secret_val": "top-secret"}
    cyclic["self"] = cyclic

    redacted = _redact_secrets(None, "info", {"payload": cyclic})
    assert redacted["payload"]["secret_val"] == REDACTED
    assert redacted["payload"]["self"] == "<circular-reference>"


def test_traceback_db_password_and_inline_secrets_are_redacted_in_full_structlog_pipeline(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging(log_level="ERROR", log_format="json")
    logger = structlog.get_logger("test.security")
    scrypt_digest = hash_worker_token(generate_worker_token())
    raw_secret_val = "InlineSuperSecret987654"

    try:
        msg = (
            "Connection failed to postgresql+psycopg://media_user:ULTRA_SECRET_PW@127.0.0.1:5432/db "
            f"with password={raw_secret_val} worker_token=LiveBearerXYZ12345 "
            f"stored={scrypt_digest}"
        )
        raise RuntimeError(msg)
    except RuntimeError:
        logger.error("db_failure", exc_info=sys.exc_info(), fencing_token=7)

    captured = capsys.readouterr().out
    assert "ULTRA_SECRET_PW" not in captured
    assert raw_secret_val not in captured
    assert "LiveBearerXYZ12345" not in captured
    assert scrypt_digest not in captured
    assert REDACTED in captured
    assert '"fencing_token": 7' in captured or '"fencing_token":7' in captured
