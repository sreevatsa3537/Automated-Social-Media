# Automated Social Media - Autonomous AI Media Platform

A proprietary **Python 3.12 modular monolith** (`src/media_platform/`) for operating original serialized short-form media pipelines (YouTube Shorts & Instagram Reels), structured into **five strict, AST-enforced architectural planes** so it runs cleanly on a single laptop today and scales cleanly to multi-engine production, multi-laptop execution, and eventual multi-tenant SaaS.

---

## Project Implementation Status (as of 2026-12-17)

| Phase | Scope | Status | Verification |
| :--- | :--- | :--- | :--- |
| **Phase 0** | Architecture ADRs (`001`-`003`), component matrix, risk register, Mermaid diagrams, `CLAUDE.md`, host & FFmpeg `h264_qsv` audit script | **Complete** | Reconciled & AST-boundary checked |
| **Phase 1** | Packaging (`uv` + `uv.lock`), fail-fast config & recursive post-traceback log redaction, cached DB pools, composite-FK SQLAlchemy 2.0 core models, Alembic migration `001`, DB `clock_timestamp()` `SKIP LOCKED` queue (Unit-of-Work, fencing tokens, jittered backoff, operator cancellation), HMAC-signed Publish Bundle approvals with mandatory reviewer allowlist, create-only S3/Silo + Windows-safe local storage adapters, `ProductionPackageV1` / `AssetManifestV1` contracts | **Complete (Hardened)** | Green in GitHub Actions CI (`ruff`, `mypy`, 62 unit/security tests, live Postgres 16 + S3/Silo integration tests) |
| **Phase 2** | Two-phase ACID `BudgetPolicyEnforcer` (`SELECT ... FOR UPDATE`, `RESERVED -> SETTLED / FAILED_ZERO_COST / TIMEOUT_UNRECONCILED`) + `InMemoryBudgetPolicyEnforcer`, `LLMProviderPort` & `StructuredLLMGeneratorPort`, `config/model_profiles.yaml`, `StructuredLLMService` (Pydantic v2 JSON extraction, bounded auto-repair, fallback chains, `FileLLMCache`), `DeterministicMockLLMProvider`, `GeminiLLMProvider` (header auth), `OpenAICompatLLMProvider`, `scripts/benchmark_llm.py` | **Complete** | Green in GitHub Actions CI (unit tests + live Postgres 16 concurrent budget race test) |
| **Phase 3** | Fiction Engine - relational Story Bible SQLAlchemy 2.0 models (`story_series`, `story_characters`, `story_episodes`, `story_facts`, `character_knowledge_states`, `story_timeline_events`), Alembic migration `002_fiction_story_bible`, `PostgresStoryBibleRepository` & `InMemoryStoryBibleRepository`, two-stage continuity gate (`DeterministicContinuityValidator` for scene-ordered epistemic leaks, character deaths/flashbacks, hooks, cliches & pacing + optional `NarrativeContinuityCritic`), `FictionEngine` (`MAX_SCRIPT_REVISIONS=2`, `ProductionPackageV1` compiler), zero-DB `scripts/demo_fiction_episode.py` | **Core Complete** | Green in GitHub Actions CI (Alembic `001 -> 002 -> base -> 002`, zero ORM drift, validator unit tests, offline demo verified) |
| **Phase 4** | Deterministic Media Pipeline (`Kokoro-82M`/`Piper` TTS, `faster-whisper` alignment, `.ass` subtitles with `MarginV >= 420`, two-pass `-14 LUFS` sidechain mix, `FFmpeg` `h264_qsv` 2.5D renderer, `ffprobe` QA gate + `AssetManifestV1`) | **Next** | - |
| **Phase 5-6** | FastAPI + Jinja2 + HTMX Human Approval Console (HMAC + Publish Bundle lock) + Official YouTube Data API v3 / Instagram Graph API Publishers & Analytics | **Planned** | - |
| **Phase 7-13** | 3-5 Shorts/day stabilization -> Retention feedback loop -> Trend Engine -> Control Plane HTTP Worker API -> Multi-tenant SaaS (`FORCE RLS`) -> Cloud HA | **Gate-Controlled** | - |

---

## Five-Plane Architecture (Canonical)

1. **Control Plane (`src/media_platform/control/`, `web/`):** KIOSK policy supervision, two-phase budget enforcement (`budget.py`), DB-clock job leases & monotonic fencing tokens (`job_queue.py`), worker registry, and HMAC-signed Publish Bundle human approvals (`approvals.py`).
2. **Content Plane (`src/media_platform/engines/`, `contracts/`):** Pluggable `FictionEngine` (`engines/fiction/`) and future `TrendEngine`, emitting only the versioned, engine-agnostic `ProductionPackageV1` contract (`contracts/`). Zero imports from `production/` or `adapters/`.
3. **Production Plane (`src/media_platform/production/`):** Shared deterministic media pipeline producing verified MP4 outputs and `AssetManifestV1` lineage records. Zero imports from `engines/` or `adapters/`.
4. **Data Plane (`src/media_platform/db/`):** PostgreSQL 16 relational system of record with composite `(workspace_id, id)` and `(workspace_id, series_id, id)` foreign keys, `CHECK` constraints, partial indexes, and Alembic migrations (`001_initial_core`, `002_fiction_story_bible`).
5. **External Integration Plane (`src/media_platform/ports/`, `adapters/`):** Typed Python `Protocol` contracts (`ports/llm.py`, `ports/queue.py`, `ports/storage.py`) and concrete vendor adapters (`adapters/llm/`, `adapters/storage/`).

*Execution Runtime Note:* Worker processes (`worker/`, Phase 4/10) are an execution runtime topology hosting Control and Production tasks, not a 6th architectural plane. Full 5-plane absolute and relative import boundaries are enforced automatically by `tests/unit/test_architecture_boundaries.py`.

---

## Repository Layout

```text
.
├── .github/workflows/ci.yml   # Active CI: Ruff, Mypy, Unit/Security, Postgres 16 + Silo S3 + Alembic
├── config/
│   └── model_profiles.yaml    # Explicit LLM profile registry, micro-USD pricing & fallback chains
├── docker/
│   └── docker-compose.infra.yml  # Localhost-only (127.0.0.1) Postgres 16.4 + pgsty/silo S3 server
├── docs/                      # Architecture index, ADRs 001-003, component matrix, risk register, diagrams
├── scripts/
│   ├── verify_host_env.py     # Non-destructive host hardware & FFmpeg h264_qsv audit
│   ├── bootstrap.ps1 / .sh    # Local environment & Docker Data Plane bootstrap
│   ├── benchmark_llm.py       # Zero-cost Phase 2 structured LLM + FileLLMCache benchmark CLI
│   └── demo_fiction_episode.py # Zero-DB Phase 3 Fiction Engine epistemic leak & auto-repair CLI demo
├── src/media_platform/
│   ├── core/                  # Fail-fast Pydantic settings, path safety, recursive log redaction, errors
│   ├── contracts/             # ProductionPackageV1 & AssetManifestV1 canonical JSON schemas
│   ├── ports/                 # LLM, structured generator, budget, queue, and storage Protocols
│   ├── db/                    # Cached SQLAlchemy 2.0 pools, core + fiction ORM models, Alembic 001-002
│   ├── control/               # BudgetPolicyEnforcer, PostgresJobQueue, ApprovalService
│   ├── adapters/              # Gemini, OpenAI-compat, mock LLM, FileLLMCache, S3/MinIO & local storage
│   └── engines/fiction/       # Story Bible repositories, epistemic continuity validator, FictionEngine
└── tests/
    ├── unit/                  # Architecture boundaries, config, budget, LLM repair, continuity validator
    ├── security/              # Approval HMAC lock, path safety, log redaction, storage immutability
    └── integration/           # Live Postgres 16 migrations/FKs, queue races, budget races, S3 uploads
```

See [`docs/README.md`](docs/README.md) for the complete documentation map, ADRs, component matrix, risk register, and architecture diagrams.

---

## Quickstart (Windows 11 PowerShell)

```powershell
# 1. Sync latest main branch
git checkout main
git pull origin main

# 2. Run non-destructive host & FFmpeg hardware audit
#    (Add --allow-no-docker if developing without Docker Desktop)
python scripts/verify_host_env.py --allow-no-docker

# 3. Sync pinned dependencies into your active .venv
uv sync --frozen --dev --active

# 4. Run mandatory static analysis, strict typing, unit & security suites (zero Docker/DB required)
uv run --active ruff check src tests scripts
uv run --active mypy src
uv run --active pytest tests/unit tests/security

# 5. Run zero-cost, zero-DB Phase 2 & Phase 3 CLI demos
uv run --active python scripts/benchmark_llm.py --profile mock_dev --runs 3
uv run --active python scripts/demo_fiction_episode.py
```

### Live PostgreSQL 16 + S3 Integration Suite (Docker Compose or Native Postgres)

```powershell
# Start localhost-only Postgres 16.4 + Silo (S3-compatible) and apply Alembic migrations 001-002
.\scripts\bootstrap.ps1

# Verify full migration round-trip & live concurrency/storage integration tests
uv run --active alembic upgrade head
uv run --active alembic downgrade base
uv run --active alembic upgrade head

$env:RUN_INTEGRATION_TESTS="1"
$env:TEST_DATABASE_URL="postgresql+psycopg://media_user:change_me_local_dev_only@127.0.0.1:5432/media_platform"
uv run --active pytest tests/integration
```

## Quickstart (Linux / macOS)

```bash
python3 scripts/verify_host_env.py
bash scripts/bootstrap.sh
uv run ruff check src tests scripts
uv run mypy src
uv run pytest tests/unit tests/security
RUN_INTEGRATION_TESTS=1 uv run pytest tests/integration
```
