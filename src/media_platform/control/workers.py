"""Control Plane worker registration, serialized token auth, quarantine recovery, and reaping.

Explicit PostgreSQL lock protocol (aligned with `PostgresJobQueue` `Worker -> Job` order):
- `authenticate_worker_in_session(..., for_update=False)` acquires `SELECT ... FROM workers
  FOR SHARE`, serializing credential checks against concurrent token rotation or quarantine
  (`FOR UPDATE`) without blocking concurrent read-only authentications.
- Pass `for_update=True` when the caller will mutate the `Worker` row in the same Unit-of-Work
  transaction (e.g., authenticating immediately before `claim_next_job_in_session`) to prevent
  `FOR SHARE -> FOR UPDATE` lock-upgrade deadlocks.
- `WorkerSnapshot` is a point-in-time read DTO, NEVER durable bearer authorization; protected
  operations must authenticate inside the same Unit-of-Work `session`.
- `reap_stale_workers_in_session` acquires `FOR UPDATE SKIP LOCKED` using `clock_timestamp()`,
  skipping any worker currently holding a heartbeat/claim lock.

Quarantine & revocation policy:
- `set_worker_status` CANNOT transition a worker out of `QUARANTINED`.
- Reactivating a quarantined worker requires `unquarantine_worker_with_token_rotation()`, which
  atomically replaces `token_hash` with a fresh 256-bit bearer token and writes an `AuditEvent`.
- `permanently_revoke_worker()` sets `status=QUARANTINED` and writes a non-scrypt sentinel hash
  that can never authenticate or be unquarantined.

Capability trust model (staged):
- `worker.capabilities` holds Control-Plane verified scheduling capabilities (updated only via
  registration or privileged `update_capabilities`).
- Worker heartbeats can report `declared_capabilities` + `probe_version` into
  `hardware_specs["capability_report"]` without self-escalating `worker.capabilities`.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.db.models.core import AuditEvent, Worker, WorkerStatus
from media_platform.db.session import session_scope

logger = get_logger(__name__)

MIN_WORKER_TOKEN_LENGTH = 32
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"1.0"})
PERMANENTLY_REVOKED_TOKEN_HASH = "REVOKED_PERMANENTLY"  # noqa: S105

ALLOWED_WORKER_STATUS_TRANSITIONS: dict[WorkerStatus, frozenset[WorkerStatus]] = {
    WorkerStatus.ONLINE: frozenset(
        {
            WorkerStatus.DRAINING,
            WorkerStatus.OFFLINE,
            WorkerStatus.QUARANTINED,
        }
    ),
    WorkerStatus.DRAINING: frozenset(
        {
            WorkerStatus.ONLINE,
            WorkerStatus.OFFLINE,
            WorkerStatus.QUARANTINED,
        }
    ),
    WorkerStatus.OFFLINE: frozenset(
        {
            WorkerStatus.ONLINE,
            WorkerStatus.DRAINING,
            WorkerStatus.QUARANTINED,
        }
    ),
    # Leaving QUARANTINED requires atomic credential rotation via
    # `unquarantine_worker_with_token_rotation_in_session()`.
    WorkerStatus.QUARANTINED: frozenset(),
}

_SCRYPT_SCHEME = "scrypt"
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_SALT_BYTES = 16
_SCRYPT_MAXMEM = 32 * 1024 * 1024
_CAPABILITY_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")


def generate_worker_token() -> str:
    """Generate a 256-bit cryptographically random URL-safe bearer token."""
    return secrets.token_urlsafe(32)


def hash_worker_token(raw_token: str) -> str:
    """Derive a self-describing salted scrypt hash fitting within `workers.token_hash` (<=128 chars)."""
    cleaned = raw_token.strip()
    if len(cleaned) < MIN_WORKER_TOKEN_LENGTH or cleaned != raw_token:
        msg = (
            f"Worker bearer token must be at least {MIN_WORKER_TOKEN_LENGTH} characters "
            "with no leading or trailing whitespace."
        )
        raise SecurityViolationError(msg)
    salt = secrets.token_bytes(_SCRYPT_SALT_BYTES)
    derived = hashlib.scrypt(
        cleaned.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )
    return f"{_SCRYPT_SCHEME}${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_worker_token(raw_token: str, stored_hash: str) -> bool:
    """Verify a presented worker token against a stored salted scrypt hash in constant time."""
    if not raw_token or raw_token != raw_token.strip() or not stored_hash:
        return False
    if stored_hash == PERMANENTLY_REVOKED_TOKEN_HASH:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != _SCRYPT_SCHEME:
        return False
    try:
        n_val = int(parts[1])
        r_val = int(parts[2])
        p_val = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected_dk = bytes.fromhex(parts[5])
    except ValueError:
        return False

    if (
        n_val < 1024
        or n_val > 131072
        or (n_val & (n_val - 1)) != 0
        or r_val < 1
        or r_val > 16
        or p_val < 1
        or p_val > 8
        or (128 * n_val * r_val * p_val) > _SCRYPT_MAXMEM
        or len(salt) < _SCRYPT_SALT_BYTES
        or len(expected_dk) != _SCRYPT_DKLEN
    ):
        return False

    try:
        computed = hashlib.scrypt(
            raw_token.encode("utf-8"),
            salt=salt,
            n=n_val,
            r=r_val,
            p=p_val,
            maxmem=_SCRYPT_MAXMEM,
            dklen=len(expected_dk),
        )
    except ValueError:
        return False
    return hmac.compare_digest(computed, expected_dk)


def normalize_capabilities(capabilities: Sequence[str]) -> list[str]:
    """Validate, lowercase, deduplicate, and sort worker capability tags."""
    normalized: set[str] = set()
    for raw in capabilities:
        cap = raw.strip().lower()
        if not cap or not _CAPABILITY_RE.match(cap):
            msg = f"Invalid worker capability tag: '{raw}'."
            raise ValidationGateError(msg, context={"capability": raw})
        normalized.add(cap)
    return sorted(normalized)


def _get_db_clock(session: Session) -> datetime:
    now = session.scalar(select(func.clock_timestamp()))
    if not isinstance(now, datetime):
        msg = "PostgreSQL did not return a valid datetime for clock_timestamp()."
        raise RuntimeError(msg)
    return now


class WorkerSnapshot(BaseModel):
    """Immutable point-in-time view of a registered worker (excludes token hash).

    Do NOT cache or treat `WorkerSnapshot` as durable bearer authorization across transactions.
    """

    model_config = ConfigDict(frozen=True)

    worker_id: uuid.UUID
    hostname: str
    os_platform: str
    app_version: str
    protocol_version: str
    capabilities: tuple[str, ...]
    declared_capabilities: tuple[str, ...] = ()
    capability_probe_version: str | None = None
    hardware_specs: dict[str, Any]
    status: WorkerStatus
    last_heartbeat_at: datetime
    created_at: datetime

    @classmethod
    def from_orm_worker(cls, worker: Worker) -> WorkerSnapshot:
        specs = dict(worker.hardware_specs)
        cap_report = specs.get("capability_report")
        declared: tuple[str, ...] = ()
        probe_version: str | None = None
        if isinstance(cap_report, dict):
            raw_declared = cap_report.get("declared_capabilities", ())
            if isinstance(raw_declared, list):
                declared = tuple(sorted(set(str(item) for item in raw_declared)))
            raw_ver = cap_report.get("probe_version")
            if isinstance(raw_ver, str) and raw_ver.strip():
                probe_version = raw_ver.strip()

        return cls(
            worker_id=worker.id,
            hostname=worker.hostname,
            os_platform=worker.os_platform,
            app_version=worker.app_version,
            protocol_version=worker.protocol_version,
            capabilities=tuple(sorted(set(worker.capabilities))),
            declared_capabilities=declared,
            capability_probe_version=probe_version,
            hardware_specs=specs,
            status=WorkerStatus(worker.status),
            last_heartbeat_at=worker.last_heartbeat_at,
            created_at=worker.created_at,
        )


class RegisteredWorker(BaseModel):
    """Returned once on worker registration or token rotation with SecretStr bearer token."""

    model_config = ConfigDict(frozen=True)

    worker: WorkerSnapshot
    bearer_token: SecretStr


class WorkerRegistryService:
    """Control Plane service managing worker registration, serialized auth, status, and reaping."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def _record_audit(
        self,
        session: Session,
        *,
        actor: str,
        event_type: str,
        worker_id: uuid.UUID,
        details: dict[str, Any],
    ) -> None:
        session.add(
            AuditEvent(
                workspace_id=None,
                actor=actor,
                event_type=event_type,
                resource_type="worker",
                resource_id=str(worker_id),
                details_json=details,
            )
        )

    def _validate_non_empty(self, field_name: str, value: str, max_len: int) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > max_len:
            msg = f"Worker {field_name} must be 1..{max_len} non-whitespace characters."
            raise ValidationGateError(msg, context={"field": field_name})
        return cleaned

    def _validate_reason(self, reason: str, *, min_len: int = 5) -> str:
        cleaned = reason.strip()
        if len(cleaned) < min_len:
            msg = f"Privileged worker security action requires a reason (>= {min_len} chars)."
            raise ValidationGateError(msg)
        return cleaned[:1000]

    def _lock_and_verify_credentials_in_session(
        self,
        session: Session,
        *,
        worker_id: uuid.UUID,
        raw_token: str,
        for_update: bool,
    ) -> Worker:
        stmt = select(Worker).where(Worker.id == worker_id)
        stmt = stmt.with_for_update() if for_update else stmt.with_for_update(read=True)
        worker = session.scalar(stmt)
        if worker is None or not verify_worker_token(raw_token, worker.token_hash):
            with bind_log_context(worker_id=worker_id):
                logger.warning("worker_auth_failed")
            msg = f"Worker authentication failed for worker {worker_id}."
            raise SecurityViolationError(msg, context={"worker_id": str(worker_id)})
        return worker

    def register_worker_in_session(
        self,
        session: Session,
        *,
        hostname: str,
        os_platform: str,
        app_version: str,
        capabilities: Sequence[str] = (),
        hardware_specs: dict[str, Any] | None = None,
        protocol_version: str = "1.0",
        actor: str = "system",
    ) -> RegisteredWorker:
        """Register a new ONLINE worker and issue a one-time 256-bit bearer token."""
        clean_host = self._validate_non_empty("hostname", hostname, 128)
        clean_os = self._validate_non_empty("os_platform", os_platform, 64)
        clean_ver = self._validate_non_empty("app_version", app_version, 32)
        clean_actor = self._validate_non_empty("actor", actor, 128)
        clean_proto = protocol_version.strip()
        if clean_proto not in SUPPORTED_PROTOCOL_VERSIONS:
            msg = f"Unsupported worker protocol_version '{protocol_version}'."
            raise ValidationGateError(msg, context={"protocol_version": protocol_version})

        norm_caps = normalize_capabilities(capabilities)
        db_now = _get_db_clock(session)
        specs = dict(hardware_specs) if hardware_specs is not None else {}
        specs["verified_capabilities_meta"] = {
            "verified_by": clean_actor,
            "verified_at": db_now.astimezone(UTC).isoformat(),
        }

        raw_token = generate_worker_token()
        token_digest = hash_worker_token(raw_token)

        worker = Worker(
            id=uuid.uuid4(),
            hostname=clean_host,
            os_platform=clean_os,
            app_version=clean_ver,
            protocol_version=clean_proto,
            capabilities=norm_caps,
            hardware_specs=specs,
            status=WorkerStatus.ONLINE.value,
            token_hash=token_digest,
            last_heartbeat_at=db_now,
            created_at=db_now,
        )
        session.add(worker)
        session.flush()

        self._record_audit(
            session,
            actor=clean_actor,
            event_type="WORKER_REGISTERED",
            worker_id=worker.id,
            details={
                "hostname": clean_host,
                "os_platform": clean_os,
                "app_version": clean_ver,
                "protocol_version": clean_proto,
                "capabilities": norm_caps,
            },
        )
        session.flush()

        snapshot = WorkerSnapshot.from_orm_worker(worker)
        with bind_log_context(worker_id=worker.id):
            logger.info(
                "worker_registered",
                hostname=clean_host,
                os_platform=clean_os,
                app_version=clean_ver,
                capabilities=norm_caps,
            )
        return RegisteredWorker(worker=snapshot, bearer_token=SecretStr(raw_token))

    def register_worker(
        self,
        *,
        hostname: str,
        os_platform: str,
        app_version: str,
        capabilities: Sequence[str] = (),
        hardware_specs: dict[str, Any] | None = None,
        protocol_version: str = "1.0",
        actor: str = "system",
    ) -> RegisteredWorker:
        with session_scope(self._session_factory) as session:
            return self.register_worker_in_session(
                session,
                hostname=hostname,
                os_platform=os_platform,
                app_version=app_version,
                capabilities=capabilities,
                hardware_specs=hardware_specs,
                protocol_version=protocol_version,
                actor=actor,
            )

    def authenticate_worker_in_session(
        self,
        session: Session,
        *,
        worker_id: uuid.UUID,
        raw_token: str,
        allow_statuses: Collection[WorkerStatus] | None = None,
        for_update: bool = False,
    ) -> WorkerSnapshot:
        """Lock Worker (FOR SHARE or FOR UPDATE) and verify token/status transactionally.

        Serializes against concurrent `rotate_worker_token`, `set_worker_status`, and
        `permanently_revoke_worker` (`FOR UPDATE`) so stale credentials cannot race past
        in-flight revocation.
        """
        worker = self._lock_and_verify_credentials_in_session(
            session,
            worker_id=worker_id,
            raw_token=raw_token,
            for_update=for_update,
        )

        status = WorkerStatus(worker.status)
        if status == WorkerStatus.QUARANTINED:
            with bind_log_context(worker_id=worker_id):
                logger.warning("worker_auth_blocked_quarantined")
            msg = f"Worker {worker_id} is QUARANTINED and revoked."
            raise SecurityViolationError(msg, context={"worker_id": str(worker_id)})

        if allow_statuses is not None and status not in set(allow_statuses):
            msg = f"Worker {worker_id} status '{status.value}' is not permitted for this operation."
            raise SecurityViolationError(
                msg,
                context={"worker_id": str(worker_id), "status": status.value},
            )

        return WorkerSnapshot.from_orm_worker(worker)

    def authenticate_worker(
        self,
        *,
        worker_id: uuid.UUID,
        raw_token: str,
        allow_statuses: Collection[WorkerStatus] | None = None,
    ) -> WorkerSnapshot:
        with session_scope(self._session_factory) as session:
            return self.authenticate_worker_in_session(
                session,
                worker_id=worker_id,
                raw_token=raw_token,
                allow_statuses=allow_statuses,
            )

    def heartbeat_worker_in_session(
        self,
        session: Session,
        *,
        worker_id: uuid.UUID,
        raw_token: str,
        declared_capabilities: Sequence[str] | None = None,
        probe_version: str | None = None,
        hardware_specs: dict[str, Any] | None = None,
        revive_offline: bool = False,
    ) -> WorkerSnapshot:
        """Authenticate worker under FOR UPDATE, refresh DB-clock heartbeat, and record probes.

        Security invariants:
        - Quarantined workers can NEVER heartbeat or self-revive.
        - Worker-reported `declared_capabilities` are recorded strictly as unverified metadata in
          `hardware_specs["capability_report"]` and NEVER escalate `worker.capabilities`.
        """
        worker = self._lock_and_verify_credentials_in_session(
            session,
            worker_id=worker_id,
            raw_token=raw_token,
            for_update=True,
        )

        status = WorkerStatus(worker.status)
        if status == WorkerStatus.QUARANTINED:
            msg = f"Quarantined worker {worker_id} cannot send heartbeats."
            raise SecurityViolationError(msg, context={"worker_id": str(worker_id)})

        db_now = _get_db_clock(session)
        if status == WorkerStatus.OFFLINE:
            if not revive_offline:
                msg = f"Offline worker {worker_id} cannot heartbeat without explicit revive."
                raise SecurityViolationError(msg, context={"worker_id": str(worker_id)})
            worker.status = WorkerStatus.ONLINE.value
            self._record_audit(
                session,
                actor=f"worker:{worker_id}",
                event_type="WORKER_REVIVED",
                worker_id=worker_id,
                details={"previous_status": status.value, "new_status": WorkerStatus.ONLINE.value},
            )

        updated_specs = dict(worker.hardware_specs)
        if hardware_specs is not None:
            for key, value in hardware_specs.items():
                if key != "verified_capabilities_meta":
                    updated_specs[key] = value

        if declared_capabilities is not None:
            norm_declared = normalize_capabilities(declared_capabilities)
            updated_specs["capability_report"] = {
                "declared_capabilities": norm_declared,
                "reported_at": db_now.astimezone(UTC).isoformat(),
                "probe_version": probe_version.strip()[:64] if probe_version else None,
            }

        if hardware_specs is not None or declared_capabilities is not None:
            worker.hardware_specs = updated_specs

        worker.last_heartbeat_at = db_now
        session.flush()

        snapshot = WorkerSnapshot.from_orm_worker(worker)
        with bind_log_context(worker_id=worker.id):
            logger.info("worker_heartbeat", status=snapshot.status.value)
        return snapshot

    def heartbeat_worker(
        self,
        *,
        worker_id: uuid.UUID,
        raw_token: str,
        declared_capabilities: Sequence[str] | None = None,
        probe_version: str | None = None,
        hardware_specs: dict[str, Any] | None = None,
        revive_offline: bool = False,
    ) -> WorkerSnapshot:
        with session_scope(self._session_factory) as session:
            return self.heartbeat_worker_in_session(
                session,
                worker_id=worker_id,
                raw_token=raw_token,
                declared_capabilities=declared_capabilities,
                probe_version=probe_version,
                hardware_specs=hardware_specs,
                revive_offline=revive_offline,
            )

    def update_capabilities_in_session(
        self,
        session: Session,
        *,
        worker_id: uuid.UUID,
        capabilities: Sequence[str],
        hardware_specs: dict[str, Any] | None = None,
        actor: str = "operator",
    ) -> WorkerSnapshot:
        """Update Control-Plane verified scheduling capabilities for an existing worker."""
        clean_actor = self._validate_non_empty("actor", actor, 128)
        norm_caps = normalize_capabilities(capabilities)

        worker = session.scalar(select(Worker).where(Worker.id == worker_id).with_for_update())
        if worker is None:
            msg = f"Worker not found: {worker_id}"
            raise LookupError(msg)

        db_now = _get_db_clock(session)
        previous_caps = list(worker.capabilities)
        worker.capabilities = norm_caps
        specs = dict(worker.hardware_specs)
        if hardware_specs is not None:
            specs.update(hardware_specs)
        specs["verified_capabilities_meta"] = {
            "verified_by": clean_actor,
            "verified_at": db_now.astimezone(UTC).isoformat(),
        }
        worker.hardware_specs = specs
        session.flush()

        self._record_audit(
            session,
            actor=clean_actor,
            event_type="WORKER_CAPABILITIES_UPDATED",
            worker_id=worker.id,
            details={"previous_capabilities": previous_caps, "capabilities": norm_caps},
        )
        session.flush()

        with bind_log_context(worker_id=worker.id):
            logger.info("worker_capabilities_updated", actor=clean_actor, capabilities=norm_caps)
        return WorkerSnapshot.from_orm_worker(worker)

    def update_capabilities(
        self,
        *,
        worker_id: uuid.UUID,
        capabilities: Sequence[str],
        hardware_specs: dict[str, Any] | None = None,
        actor: str = "operator",
    ) -> WorkerSnapshot:
        with session_scope(self._session_factory) as session:
            return self.update_capabilities_in_session(
                session,
                worker_id=worker_id,
                capabilities=capabilities,
                hardware_specs=hardware_specs,
                actor=actor,
            )

    def set_worker_status_in_session(
        self,
        session: Session,
        *,
        worker_id: uuid.UUID,
        status: WorkerStatus,
        actor: str,
        reason: str = "",
    ) -> WorkerSnapshot:
        """Transition worker status under explicit policy (cannot reactivate QUARANTINED)."""
        clean_actor = self._validate_non_empty("actor", actor, 128)
        worker = session.scalar(select(Worker).where(Worker.id == worker_id).with_for_update())
        if worker is None:
            msg = f"Worker not found: {worker_id}"
            raise LookupError(msg)

        current = WorkerStatus(worker.status)
        if current == status:
            return WorkerSnapshot.from_orm_worker(worker)

        if current == WorkerStatus.QUARANTINED:
            msg = (
                f"Cannot reactivate QUARANTINED worker {worker_id} via set_worker_status; "
                "use unquarantine_worker_with_token_rotation() so compromised credentials "
                "are atomically rotated."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "worker_id": str(worker_id),
                    "previous_status": current.value,
                    "requested_status": status.value,
                },
            )

        if status not in ALLOWED_WORKER_STATUS_TRANSITIONS[current]:
            msg = f"Illegal worker status transition: '{current.value}' -> '{status.value}'."
            raise ValidationGateError(
                msg,
                context={
                    "worker_id": str(worker_id),
                    "previous_status": current.value,
                    "requested_status": status.value,
                },
            )

        worker.status = status.value
        session.flush()

        self._record_audit(
            session,
            actor=clean_actor,
            event_type=f"WORKER_STATUS_{status.value}",
            worker_id=worker.id,
            details={
                "previous_status": current.value,
                "new_status": status.value,
                "reason": reason[:1000],
            },
        )
        session.flush()

        with bind_log_context(worker_id=worker.id):
            logger.info(
                "worker_status_changed",
                actor=clean_actor,
                previous_status=current.value,
                new_status=status.value,
            )
        return WorkerSnapshot.from_orm_worker(worker)

    def set_worker_status(
        self,
        *,
        worker_id: uuid.UUID,
        status: WorkerStatus,
        actor: str,
        reason: str = "",
    ) -> WorkerSnapshot:
        with session_scope(self._session_factory) as session:
            return self.set_worker_status_in_session(
                session,
                worker_id=worker_id,
                status=status,
                actor=actor,
                reason=reason,
            )

    def unquarantine_worker_with_token_rotation_in_session(
        self,
        session: Session,
        *,
        worker_id: uuid.UUID,
        actor: str,
        reason: str,
        target_status: WorkerStatus = WorkerStatus.OFFLINE,
    ) -> RegisteredWorker:
        """Privileged atomic unquarantine + fresh 256-bit credential rotation.

        Old credentials are invalidated in the exact same transaction that lifts quarantine,
        ensuring a compromised bearer token can never regain access.
        """
        clean_actor = self._validate_non_empty("actor", actor, 128)
        clean_reason = self._validate_reason(reason)
        if target_status not in {WorkerStatus.OFFLINE, WorkerStatus.ONLINE}:
            msg = (
                "unquarantine_worker_with_token_rotation target_status must be OFFLINE or ONLINE, "
                f"got '{target_status.value}'."
            )
            raise ValidationGateError(msg)

        worker = session.scalar(select(Worker).where(Worker.id == worker_id).with_for_update())
        if worker is None:
            msg = f"Worker not found: {worker_id}"
            raise LookupError(msg)

        if worker.token_hash == PERMANENTLY_REVOKED_TOKEN_HASH:
            msg = f"Worker {worker_id} is permanently revoked and cannot be unquarantined."
            raise SecurityViolationError(msg, context={"worker_id": str(worker_id)})

        if worker.status != WorkerStatus.QUARANTINED.value:
            msg = (
                f"Worker {worker_id} is in status '{worker.status}', not QUARANTINED; "
                "use rotate_worker_token() for routine rotation."
            )
            raise ValidationGateError(
                msg,
                context={"worker_id": str(worker_id), "status": worker.status},
            )

        previous_status = worker.status
        raw_token = generate_worker_token()
        worker.token_hash = hash_worker_token(raw_token)
        worker.status = target_status.value
        if target_status == WorkerStatus.ONLINE:
            worker.last_heartbeat_at = _get_db_clock(session)
        session.flush()

        self._record_audit(
            session,
            actor=clean_actor,
            event_type="WORKER_UNQUARANTINED_TOKEN_ROTATED",
            worker_id=worker.id,
            details={
                "previous_status": previous_status,
                "new_status": target_status.value,
                "token_rotated": True,
                "reason": clean_reason,
            },
        )
        session.flush()

        with bind_log_context(worker_id=worker.id):
            logger.info(
                "worker_unquarantined_token_rotated",
                actor=clean_actor,
                previous_status=previous_status,
                new_status=target_status.value,
            )
        return RegisteredWorker(
            worker=WorkerSnapshot.from_orm_worker(worker),
            bearer_token=SecretStr(raw_token),
        )

    def unquarantine_worker_with_token_rotation(
        self,
        *,
        worker_id: uuid.UUID,
        actor: str,
        reason: str,
        target_status: WorkerStatus = WorkerStatus.OFFLINE,
    ) -> RegisteredWorker:
        with session_scope(self._session_factory) as session:
            return self.unquarantine_worker_with_token_rotation_in_session(
                session,
                worker_id=worker_id,
                actor=actor,
                reason=reason,
                target_status=target_status,
            )

    def permanently_revoke_worker_in_session(
        self,
        session: Session,
        *,
        worker_id: uuid.UUID,
        actor: str,
        reason: str,
    ) -> WorkerSnapshot:
        """Irreversibly quarantine a worker and destroy its stored credential hash."""
        clean_actor = self._validate_non_empty("actor", actor, 128)
        clean_reason = self._validate_reason(reason)

        worker = session.scalar(select(Worker).where(Worker.id == worker_id).with_for_update())
        if worker is None:
            msg = f"Worker not found: {worker_id}"
            raise LookupError(msg)

        previous_status = worker.status
        worker.status = WorkerStatus.QUARANTINED.value
        worker.token_hash = PERMANENTLY_REVOKED_TOKEN_HASH
        session.flush()

        self._record_audit(
            session,
            actor=clean_actor,
            event_type="WORKER_PERMANENTLY_REVOKED",
            worker_id=worker.id,
            details={
                "previous_status": previous_status,
                "new_status": WorkerStatus.QUARANTINED.value,
                "permanently_revoked": True,
                "reason": clean_reason,
            },
        )
        session.flush()

        with bind_log_context(worker_id=worker.id):
            logger.warning(
                "worker_permanently_revoked",
                actor=clean_actor,
                previous_status=previous_status,
            )
        return WorkerSnapshot.from_orm_worker(worker)

    def permanently_revoke_worker(
        self,
        *,
        worker_id: uuid.UUID,
        actor: str,
        reason: str,
    ) -> WorkerSnapshot:
        with session_scope(self._session_factory) as session:
            return self.permanently_revoke_worker_in_session(
                session,
                worker_id=worker_id,
                actor=actor,
                reason=reason,
            )

    def rotate_worker_token_in_session(
        self,
        session: Session,
        *,
        worker_id: uuid.UUID,
        actor: str,
    ) -> RegisteredWorker:
        """Issue a new bearer token for a non-quarantined worker, revoking the prior token."""
        clean_actor = self._validate_non_empty("actor", actor, 128)
        worker = session.scalar(select(Worker).where(Worker.id == worker_id).with_for_update())
        if worker is None:
            msg = f"Worker not found: {worker_id}"
            raise LookupError(msg)
        if worker.status == WorkerStatus.QUARANTINED.value:
            msg = (
                f"Cannot rotate token for QUARANTINED worker {worker_id}; "
                "use unquarantine_worker_with_token_rotation() for explicit recovery."
            )
            raise SecurityViolationError(msg, context={"worker_id": str(worker_id)})

        raw_token = generate_worker_token()
        worker.token_hash = hash_worker_token(raw_token)
        session.flush()

        self._record_audit(
            session,
            actor=clean_actor,
            event_type="WORKER_TOKEN_ROTATED",
            worker_id=worker.id,
            details={"status": worker.status},
        )
        session.flush()

        with bind_log_context(worker_id=worker.id):
            logger.info("worker_token_rotated", actor=clean_actor)
        return RegisteredWorker(
            worker=WorkerSnapshot.from_orm_worker(worker),
            bearer_token=SecretStr(raw_token),
        )

    def rotate_worker_token(
        self,
        *,
        worker_id: uuid.UUID,
        actor: str,
    ) -> RegisteredWorker:
        with session_scope(self._session_factory) as session:
            return self.rotate_worker_token_in_session(
                session,
                worker_id=worker_id,
                actor=actor,
            )

    def reap_stale_workers_in_session(
        self,
        session: Session,
        *,
        stale_after_seconds: int = 180,
    ) -> int:
        """Mark silent ONLINE/DRAINING workers OFFLINE using PostgreSQL clock_timestamp()."""
        if stale_after_seconds < 1:
            msg = f"stale_after_seconds must be >= 1, got {stale_after_seconds}."
            raise ValueError(msg)

        db_now = _get_db_clock(session)
        cutoff = db_now - timedelta(seconds=stale_after_seconds)
        stmt = (
            select(Worker)
            .where(
                Worker.status.in_([WorkerStatus.ONLINE.value, WorkerStatus.DRAINING.value]),
                Worker.last_heartbeat_at <= cutoff,
            )
            .with_for_update(skip_locked=True)
        )
        reaped = 0
        for worker in session.scalars(stmt):
            prev_status = worker.status
            worker.status = WorkerStatus.OFFLINE.value
            self._record_audit(
                session,
                actor="system:worker_reaper",
                event_type="WORKER_REAPED_OFFLINE",
                worker_id=worker.id,
                details={
                    "previous_status": prev_status,
                    "stale_after_seconds": stale_after_seconds,
                },
            )
            with bind_log_context(worker_id=worker.id):
                logger.warning(
                    "worker_reaped_offline",
                    previous_status=prev_status,
                    stale_after_seconds=stale_after_seconds,
                )
            reaped += 1
        session.flush()
        return reaped

    def reap_stale_workers(self, *, stale_after_seconds: int = 180) -> int:
        with session_scope(self._session_factory) as session:
            return self.reap_stale_workers_in_session(
                session,
                stale_after_seconds=stale_after_seconds,
            )
