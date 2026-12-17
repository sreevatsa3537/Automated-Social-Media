# Documentation Index

Canonical architecture records, operational guardrails, and CI references for **Automated Social Media** (`src/media_platform/`).

*Last updated: 2026-12-17 (Phases 0-3 merged to `main`; adversarial audit remediation branch `audit/adversarial-remediation-2026-12` under PR #7).*

---

## Top-Level Project Guides & Audit Reports

| Document | Purpose |
| :--- | :--- |
| [`README.md`](../README.md) | Project status by phase, 5-plane overview, repository layout, and local/CI quickstart commands |
| [`CLAUDE.md`](../CLAUDE.md) | Hard security, budget, reliability, and architectural invariants for contributors and coding agents |
| [`audit/ENGINEERING_AUDIT.md`](audit/ENGINEERING_AUDIT.md) | Full repository audit assessment, subsystem before/after ratings, and Phase 4–6 product completion review |
| [`audit/FINDINGS.md`](audit/FINDINGS.md) | Actionable severity-rated findings register (`AUD-01` through `AUD-20`) with root causes and status |
| [`audit/REMEDIATION_ROADMAP.md`](audit/REMEDIATION_ROADMAP.md) | Phased remediation and product completion milestones (`M1`–`M6`) with acceptance criteria |
| [`audit/TEST_RESULTS.md`](audit/TEST_RESULTS.md) | Recorded local and GitHub Actions CI commands, results, workflow links, and unverified areas |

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
| [`github-actions-ci.yml`](ci/github-actions-ci.yml) | Reference CI template. Sync to [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) locally (`workflow` Git scope). |
