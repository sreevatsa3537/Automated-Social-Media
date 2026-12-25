"""Unit and security tests for WorkerRegistryService token hashing, capabilities, and logging."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr

from media_platform.control.workers import (
    ALLOWED_WORKER_STATUS_TRANSITIONS,
    PERMANENTLY_REVOKED_TOKEN_HASH,
    RegisteredWorker,
    WorkerSnapshot,
    generate_worker_token,
    hash_worker_token,
    normalize_capabilities,
    verify_worker_token,
)
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import REDACTED, bind_log_context, configure_logging, get_logger
from media_platform.db.models.core import Worker, WorkerStatus


def test_worker_token_generation_hashing_and_constant_time_verification() -> None:
    cred_a = generate_worker_token()
    cred_b = generate_worker_token()
    assert cred_a != cred_b
    assert len(cred_a) >= 32

    digest_1 = hash_worker_token(cred_a)
    digest_2 = hash_worker_token(cred_a)
    assert digest_1 != digest_2  # Random per-token salt
    assert len(digest_1) <= 128  # Fits workers.token_hash VARCHAR(128)
    assert digest_1.startswith("scrypt$")

    assert verify_worker_token(cred_a, digest_1) is True
    assert verify_worker_token(cred_a, digest_2) is True
    assert verify_worker_token(cred_b, digest_1) is False
    assert verify_worker_token(f" {cred_a} ", digest_1) is False
    assert verify_worker_token("", digest_1) is False
    assert verify_worker_token(cred_a, PERMANENTLY_REVOKED_TOKEN_HASH) is False
    assert verify_worker_token(cred_a, "sha256$invalid") is False
    assert verify_worker_token(cred_a, "scrypt$16384$8$1$not-hex$not-hex") is False
    # Excessive memory/work factor rejected fail-closed
    oversized = f"scrypt$131072$16$4${'ab' * 16}${'cd' * 32}"
    assert verify_worker_token(cred_a, oversized) is False

    with pytest.raises(SecurityViolationError, match="at least 32 characters"):
        hash_worker_token("short-value")

    with pytest.raises(SecurityViolationError, match="whitespace"):
        hash_worker_token(f" {cred_a}")


def test_worker_status_transition_policy_forbids_direct_unquarantine() -> None:
    assert ALLOWED_WORKER_STATUS_TRANSITIONS[WorkerStatus.QUARANTINED] == frozenset()
    assert WorkerStatus.QUARANTINED in ALLOWED_WORKER_STATUS_TRANSITIONS[WorkerStatus.ONLINE]
    assert WorkerStatus.QUARANTINED in ALLOWED_WORKER_STATUS_TRANSITIONS[WorkerStatus.OFFLINE]


def test_normalize_capabilities_deduplicates_lowercases_and_blocks_invalid() -> None:
    normalized = normalize_capabilities(["FFMPEG_QSV", "kokoro_onnx", "ffmpeg_qsv", "  whisper:v3 "])
    assert normalized == ["ffmpeg_qsv", "kokoro_onnx", "whisper:v3"]

    for bad in ("", "   ", "bad space", "../escape", "ffmpeg;rm -rf /"):
        with pytest.raises(ValidationGateError, match="Invalid worker capability"):
            normalize_capabilities([bad])


def test_worker_snapshot_separates_verified_and_declared_capabilities() -> None:
    now = datetime.now(UTC)
    orm_worker = Worker(
        id=uuid.uuid4(),
        hostname="yoga-pro-7",
        os_platform="windows-11",
        app_version="0.1.0",
        protocol_version="1.0",
        capabilities=["kokoro_onnx"],
        hardware_specs={
            "capability_report": {
                "declared_capabilities": ["ffmpeg_qsv", "kokoro_onnx"],
                "probe_version": "probe-1.0",
            }
        },
        status=WorkerStatus.ONLINE.value,
        token_hash=PERMANENTLY_REVOKED_TOKEN_HASH,
        last_heartbeat_at=now,
        created_at=now,
    )
    snap = WorkerSnapshot.from_orm_worker(orm_worker)
    assert snap.capabilities == ("kokoro_onnx",)
    assert snap.declared_capabilities == ("ffmpeg_qsv", "kokoro_onnx")
    assert snap.capability_probe_version == "probe-1.0"


def test_registered_worker_redacts_bearer_token_in_repr_and_structured_logs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = datetime.now(UTC)
    wid = uuid.uuid4()
    raw_cred = generate_worker_token()
    reg = RegisteredWorker(
        worker=WorkerSnapshot(
            worker_id=wid,
            hostname="yoga-pro-7",
            os_platform="windows-11",
            app_version="0.1.0",
            protocol_version="1.0",
            capabilities=("ffmpeg_qsv",),
            hardware_specs={"ram_gb": 32},
            status=WorkerStatus.ONLINE,
            last_heartbeat_at=now,
            created_at=now,
        ),
        bearer_token=SecretStr(raw_cred),
    )

    assert raw_cred not in repr(reg)

    configure_logging(log_level="INFO", log_format="json")
    log = get_logger("tests.unit.workers")
    with bind_log_context(worker_id=wid, fencing_token=9):
        log.info("worker_check", worker_token=raw_cred, capabilities=list(reg.worker.capabilities))

    raw_line = capsys.readouterr().out.strip().splitlines()[-1]
    payload = json.loads(raw_line)
    assert payload["worker_id"] == str(wid)
    assert payload["fencing_token"] == 9
    assert payload["worker_token"] == REDACTED
    assert raw_cred not in raw_line
