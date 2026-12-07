# ADR-002: PostgreSQL 16 from Day One with Pluggable Object Storage (Reject SQLite)

- **Status:** Accepted (Revised 2026-12-07)
- **Date:** 2026-12-06 (Revised 2026-12-07 after Phase 0/1 adversarial audit & Windows Home WSL2 friction)

## Context
The original blueprint proposed SQLite for local development and PostgreSQL for production. Meanwhile, local Windows Home machines can encounter WSL2/Docker Desktop installation friction while native Python + FFmpeg (`h264_qsv`) run cleanly.

## Decision
1. **PostgreSQL 16 is mandatory from Day 1 (SQLite is permanently forbidden):** Enforced via `DatabaseSettings` validation. All job leases, `FOR UPDATE SKIP LOCKED` claims, composite workspace foreign keys, and two-phase budget reservations rely on PostgreSQL 16 ACID semantics and server `NOW()`.
2. **Flexible Local Dev Host Topology, Strict CI Parity:**
   - Local development supports **either** `docker/docker-compose.infra.yml` (localhost-bound `127.0.0.1` PostgreSQL 16 + MinIO) **or** native PostgreSQL 16 + `LocalObjectStorageAdapter` (`STORAGE_BACKEND=local`, strictly forbidden in `staging`/`production`).
   - **GitHub Actions CI** strictly enforces Docker Compose PostgreSQL 16 + MinIO parity on every PR.
3. **Native Python Execution:** Run Python workers natively on Windows/Linux hosts to preserve direct Intel Arc `h264_qsv` / GPU hardware access without container GPU passthrough complexity.

## Rationale
- Eliminates SQLite dialect/locking drift without letting Docker Desktop WSL2 installer hangs block solo development.
- Writing all media through `ObjectStoragePort` ensures switching from local dev storage to MinIO, S3, or Cloudflare R2 is purely a configuration change.
