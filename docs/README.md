# Documentation Index

Canonical architecture records, operational guardrails, setup guides, autonomous agent skills, and audit reports for **Automated Social Media** (`src/media_platform/`).

*Last updated: 2026-12-31 (Phases 0–4, P0 Real Visuals & Open-Generative-AI, Admin ProviderPolicy, Continuity/Voice Lock + Migration `004_continuity_voice_film_cap`, `VisualDirector` + `ShotPlan`s, Multimodal Gemini Visual QA, Cross-Episode Story State & Reference Selection, Verified Artifact Checkpointing, and `AutonomousFilmOrchestrator` merged to `main` through PR #16).*

---

## Top-Level Project Guides & Autonomous Skills

| Document | Purpose |
| :--- | :--- |
| [`README.md`](../README.md) | Master project reference: end-to-end automation pipeline, phase status, 5-plane architecture, `.env` matrix, DB schema (`001`–`004`), and CLI playbooks |
| [`CLAUDE.md`](../CLAUDE.md) | Root autonomous agent operating spec, non-negotiable security/budget/visual/continuity invariants, and mandatory verification commands |
| [`.claude/skills/`](../.claude/skills/) | Task-specific Claude Code skills (`project-architecture`, `automated-pipeline-ops`, `quality-and-ci-gate`, `phase-implementation-playbook`) |

---

## Operational Setup Guides (`docs/guides/`)

| Guide | Covers |
| :--- | :--- |
| [`visual_providers.md`](guides/visual_providers.md) | Configuring real visual providers (`sd_cpp`, `muapi`, `open_gen_ai`, `wan2gp`, `hybrid`, `pexels`, `veo`, `fal`, `local_footage`), costs, and running acceptance tests |
| [`local_media_models.md`](guides/local_media_models.md) | Installing local neural engines (`VoiceStudioTTSAdapter`, `PiperTTSAdapter`, `KokoroOnnxTTSAdapter`, `FasterWhisperAlignmentAdapter`) and running `scripts/smoke_test_local_models.py` |

---

## Architecture Specifications (`docs/architecture/`)

| Document | Purpose |
| :--- | :--- |
| [`system_diagrams.md`](architecture/system_diagrams.md) | Historical baseline blueprint vs. active 5-plane gate-driven Mermaid execution diagrams |
| [`component_matrix.md`](architecture/component_matrix.md) | Plane-by-plane module ownership, forbidden import boundaries, and KIOSK deterministic authority hierarchy |
| [`risk_register.md`](architecture/risk_register.md) | Commercial, policy, budget, media, security, integrity, distributed, tenant, and quota risks (`R-01`–`R-09`) |
| [`ADR-001-five-plane-monolith.md`](architecture/ADR-001-five-plane-monolith.md) | Decision to enforce a 5-plane Python 3.12 modular monolith via automated AST import tests |
| [`ADR-002-postgres-from-day-one.md`](architecture/ADR-002-postgres-from-day-one.md) | Decision to mandate PostgreSQL 16 from Day 1 (banning SQLite) with pluggable S3/Silo & dev-only local object storage |
| [`ADR-003-defer-rust-and-n8n.md`](architecture/ADR-003-defer-rust-and-n8n.md) | Decision to permanently ban `n8n`/SQLite/MoviePy/Blender and gate heavy infrastructure behind measured bottlenecks |

---

## Engineering Audit & Verification Records (`docs/audit/`)

| Document | Purpose |
| :--- | :--- |
| [`ENGINEERING_AUDIT.md`](audit/ENGINEERING_AUDIT.md) | Full repository audit assessment, subsystem ratings, and Phase 4–6 product completion review |
| [`FINDINGS.md`](audit/FINDINGS.md) | Severity-rated findings register (`AUD-01`–`AUD-20` and `PR9-01`–`PR9-10`) with root causes and resolutions |
| [`REMEDIATION_ROADMAP.md`](audit/REMEDIATION_ROADMAP.md) | Phased remediation and product completion milestones (`M1`–`M6`) with acceptance criteria |
| [`TEST_RESULTS.md`](audit/TEST_RESULTS.md) | Recorded local and GitHub Actions CI commands, results, workflow links, and verification scope |

---

## CI Reference (`docs/ci/`)

| File | Notes |
| :--- | :--- |
| [`github-actions-ci.yml`](ci/github-actions-ci.yml) | Canonical CI workflow template synced with [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) |
