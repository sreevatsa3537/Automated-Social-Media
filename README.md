# Automated Social Media - Autonomous AI Media Platform

A proprietary **Python 3.12 modular monolith** for operating original serialized short-form media pipelines (YouTube Shorts & Instagram Reels), structured into **five strict architectural planes** so it runs cleanly on a single laptop today and scales to multi-engine production, multi-laptop execution, and eventual multi-tenant SaaS.

---

## Project Implementation Status

| Phase | Scope | Code Status | Verification Status |
| :--- | :--- | :--- | :--- |
| **Phase 0** | Architecture ADRs (001-003), component matrix, risk register, Mermaid diagrams, `CLAUDE.md`, host audit script | **Implemented** | Reconciled & AST-boundary checked |
| **Phase 1** | Packaging (`uv`), fail-fast config & recursive log redaction, cached DB pools, composite-FK SQLAlchemy 2.0 models, Alembic migration `001`, DB-clock `SKIP LOCKED` queue with Unit-of-Work & fencing tokens, HMAC approval service, S3/MinIO + local storage adapters, v1 `ProductionPackage`/`AssetManifest` contracts | **Implemented (Hardened)** | Unit + security suites written; activate CI workflow (`docs/ci/github-actions-ci.yml`) and run `pytest tests/integration` against Postgres 16 + MinIO |
| **Phase 2** | `BudgetPolicyEnforcer` (two-phase DB reservations), `LLMProviderPort` with schema-repair loop & dev cache, model adapters & benchmark CLI | **Planned** | - |
| **Phase 3** | Fiction Engine - relational Story Bible, character epistemic state tracking, 10-episode thriller planner & continuity validator | **Planned** | - |
| **Phase 4** | Deterministic Media Pipeline (`Kokoro-82M`/`Piper`, `faster-whisper`, `.ass` subtitles, `-14 LUFS` mix, `FFmpeg`, `ffprobe` QA + `AssetManifestV1`) | **Planned** | - |
| **Phase 5-6** | FastAPI + HTMX Human Approval Console (HMAC + bundle lock) + Official YouTube/Instagram Publishers & Analytics | **Planned** | - |
| **Phase 7-13** | 3-5 Shorts/day stabilization -> Retention loop -> Trend Engine -> Control Plane Worker HTTP API -> Multi-tenant SaaS (RLS) -> Cloud HA | **Gate-Controlled** | - |

---

## Five-Plane Architecture (Canonical)

1. **Control Plane (`src/media_platform/control/`, `web/`):** KIOSK policy supervision, budget enforcement, DB-clock job leases & monotonic fencing tokens, worker registry, and HMAC-signed Publish Bundle human approvals.
2. **Content Plane (`src/media_platform/engines/`, `contracts/`):** Pluggable `FictionEngine` and future `TrendEngine`, emitting only the versioned, engine-agnostic `ProductionPackageV1` contract.
3. **Production Plane (`src/media_platform/production/`):** Shared deterministic media pipeline producing verified MP4 outputs and `AssetManifestV1` lineage records.
4. **Data Plane (`src/media_platform/db/`):** PostgreSQL 16 system of record with composite `(workspace_id, id)` foreign keys, `CHECK` constraints, partial indexes, and Alembic migrations.
5. **External Integration Plane (`src/media_platform/ports/`, `adapters/`):** Typed Python `Protocol` interfaces and concrete adapters for object storage (`S3MinioStorageAdapter`, `LocalObjectStorageAdapter`), LLMs, TTS, visuals, and publishing APIs.

*Note: Worker processes (`worker/`) are a deployment execution runtime executing Control and Production logic - not a 6th architectural plane. Plane boundaries are enforced automatically by `tests/unit/test_architecture_boundaries.py`.*

See [`docs/architecture/system_diagrams.md`](docs/architecture/system_diagrams.md), [`docs/architecture/component_matrix.md`](docs/architecture/component_matrix.md), [`docs/architecture/risk_register.md`](docs/architecture/risk_register.md), and `docs/architecture/ADR-*.md` for full design records.

---

## Quickstart (Windows PowerShell)

```powershell
# 1. Pull latest main branch
git checkout main
git pull origin main

# 2. Run non-destructive host environment & FFmpeg hardware audit
#    (Add --allow-no-docker if using native PostgreSQL 16 + STORAGE_BACKEND=local)
python scripts/verify_host_env.py

# 3. Sync dependencies into your active .venv (pass --active if already activated)
uv sync --active

# 4. Run static analysis, strict typing, architecture boundary, unit & security suites
uv run --active ruff check src tests scripts
uv run --active mypy src
uv run --active pytest tests/unit tests/security

# 5. Start Docker Compose Data Plane (127.0.0.1 Postgres 16 + MinIO), migrate & verify
.\scripts\bootstrap.ps1

# 6. Run live PostgreSQL 16 + MinIO integration tests (dedicated TEST_DATABASE_URL recommended)
$env:RUN_INTEGRATION_TESTS="1"
$env:TEST_DATABASE_URL="postgresql+psycopg://media_user:change_me_local_dev_only@127.0.0.1:5432/media_platform"
uv run --active pytest tests/integration
```

## Quickstart (Linux / macOS)

```bash
python3 scripts/verify_host_env.py
bash scripts/bootstrap.sh
RUN_INTEGRATION_TESTS=1 uv run pytest tests/integration
```

## Activating GitHub Actions CI & Lockfile

```powershell
# Generate reproducible dependency lockfile and activate CI workflow from your local Git CLI
uv lock
New-Item -ItemType Directory -Force -Path ".github/workflows" | Out-Null
Copy-Item "docs/ci/github-actions-ci.yml" ".github/workflows/ci.yml"
git add uv.lock .github/workflows/ci.yml
git commit -m "chore(ci): add uv.lock and activate GitHub Actions CI workflow"
git push
```
