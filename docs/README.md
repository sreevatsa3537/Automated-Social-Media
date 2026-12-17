# Documentation Index

Canonical architecture records, operational guardrails, and CI references for **Automated Social Media** (`src/media_platform/`).

*Last updated: 2026-12-17 (Phases 0-3 merged to `main`; GitHub Actions CI green across lint, strict typing, unit/security, Alembic `001 -> 002`, PostgreSQL 16 concurrency, and S3 integration suites).*

---

## Top-Level Project Guides

| Document | Purpose |
| :--- | :--- |
| [`README.md`](../README.md) | Project status by phase, 5-plane overview, repository layout, and local/CI quickstart commands |
| [`CLAUDE.md`](../CLAUDE.md) | Hard security, budget, reliability, and architectural invariants for contributors and coding agents |

---

## Architecture Specifications (`docs/architecture/`)

| Document | Covers |
| :--- | :--- |
| [`system_diagrams.md`](architecture/system_diagrams.md) | Historical baseline blueprint vs. active 5-plane gate-driven Mermaid execution diagrams |
| [`component_matrix.md`](architecture/component_matrix.md) | Plane-by-plane module ownership, forbidden import boundaries, and KIOSK deterministic authority hierarchy |
| [`risk_register.md`](architecture/risk_register.md) | Commercial, policy, budget, media, security, integrity, distributed, tenant, and quota risks (`R-01` to `R-09`) with live implementation status |
| [`ADR-001-five-plane-monolith.md`](architecture/ADR-001-five-plane-monolith.md) | Decision to enforce a 5-plane Python 3.12 modular monolith via automated AST import tests |
| [`ADR-002-postgres-from-day-one.md`](architecture/ADR-002-postgres-from-day-one.md) | Decision to mandate PostgreSQL 16 from Day 1 (banning SQLite) with pluggable S3/Silo & dev-only local object storage |
| [`ADR-003-defer-rust-and-n8n.md`](architecture/ADR-003-defer-rust-and-n8n.md) | Decision to permanently ban `n8n`/SQLite/MoviePy/Blender and gate heavy infrastructure behind measured bottlenecks |

---

## CI Reference (`docs/ci/`)

| File | Notes |
| :--- | :--- |
| [`github-actions-ci.yml`](ci/github-actions-ci.yml) | Reference CI template. The active workflow runs from [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) on every PR and push to `main`. |
