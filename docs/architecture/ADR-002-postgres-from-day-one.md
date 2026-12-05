# ADR-002: PostgreSQL 16 + MinIO from Day One (Reject SQLite)

- **Status:** Accepted
- **Date:** 2026-12-06

## Context
The original blueprint proposed SQLite for local development and PostgreSQL for central production, alongside local filesystem storage for early artifacts.

## Decision
Run **PostgreSQL 16** and **MinIO (S3-compatible)** via `docker/docker-compose.infra.yml` starting in Phase 1, while executing Python workers natively on Windows 11 / Linux to preserve direct GPU/QSV hardware access.

## Rationale
- SQLite lacks `SELECT ... FOR UPDATE SKIP LOCKED` needed for concurrent crash-safe job leases and exhibits JSONB / UUID dialect drift compared to PostgreSQL.
- Writing artifacts through `ObjectStoragePort` against local MinIO means moving to multi-laptop or cloud S3/R2 in Phase 10 is a single `.env` URL change.
- Native Python execution avoids WSL2 GPU passthrough complexity on the Intel Core Ultra 9 285H laptop.
