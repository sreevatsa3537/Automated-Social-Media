# ADR-002: PostgreSQL 16 from Day One with Pluggable Object Storage (Reject SQLite)

- **Status:** Accepted (Revised 2026-12-17)
- **Date:** 2026-12-06 (Revised 2026-12-07 for Windows WSL2 flexibility; revised 2026-12-17 for S3/Silo Compose image parity)

## Context
The original blueprint proposed SQLite for local development and PostgreSQL for production. Meanwhile, local Windows Home machines can encounter WSL2/Docker Desktop installation friction while native Python + FFmpeg (`h264_qsv`) run cleanly. Additionally, upstream MinIO removed `minio/minio` and `minio/mc` tags from Docker Hub in late 2026, breaking unauthenticated CI image pulls.

## Decision
1. **PostgreSQL 16 is mandatory from Day 1 (SQLite is permanently forbidden):** Enforced via `DatabaseSettings` validation. All job leases, `FOR UPDATE SKIP LOCKED` claims, composite `(workspace_id, ...)` foreign keys across core and Story Bible tables (Migrations `001`-`002`), and two-phase budget reservations rely on PostgreSQL 16 ACID semantics and live `clock_timestamp()`.
2. **Flexible Local Dev Host Topology, Strict CI Parity:**
   - Local development supports **either** `docker/docker-compose.infra.yml` (localhost-bound `127.0.0.1` `postgres:16.4-alpine` + `pgsty/silo:latest` S3-compatible object store) **or** native PostgreSQL 16 + `LocalObjectStorageAdapter` (`STORAGE_BACKEND=local`, strictly forbidden in `staging`/`production`), alongside zero-DB in-memory ports (`InMemoryBudgetPolicyEnforcer`, `InMemoryStoryBibleRepository`) for fast unit testing and CLI demos.
   - **GitHub Actions CI (`.github/workflows/ci.yml`)** strictly enforces Docker Compose PostgreSQL 16 + S3/Silo parity, Alembic `upgrade head -> downgrade base -> upgrade head`, and live concurrency integration tests on every PR and push to `main`.
3. **Native Python Execution:** Run Python workers natively on Windows/Linux hosts to preserve direct Intel Arc `h264_qsv` / GPU hardware access without container GPU passthrough complexity.

## Rationale
- Eliminates SQLite dialect/locking drift without letting Docker Desktop WSL2 installer hangs block solo development.
- Dropping the redundant `minio-init` container (relying on `S3MinioStorageAdapter.ensure_bucket()`) and using `pgsty/silo:latest` restores reliable, unauthenticated S3-compatible integration testing in CI.
- Writing all media through `ObjectStoragePort` ensures switching from local dev storage to Silo/MinIO, AWS S3, or Cloudflare R2 is purely a configuration change.
