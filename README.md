# Automated Social Media — Autonomous AI Media Platform

A proprietary **Python 3.12 modular monolith** (`src/media_platform/`) for operating original, serialized short-form media pipelines (YouTube Shorts & Instagram Reels). Structured into **five strict, AST-enforced architectural planes** backed by **PostgreSQL 16**, **S3-compatible object storage**, and **deterministic FFmpeg rendering**, it runs cleanly on a single laptop today at `$0.00` default spend while preserving clean boundaries for multi-engine production, multi-laptop execution, and eventual multi-tenant SaaS.

*Last updated: 2026-12-25 (`main` @ PR #11 — Phases 0–4, Milestone M2, and PR #9 security/lifecycle hardening complete and green in GitHub Actions CI).*

---

## Project Implementation Status (as of 2026-12-25)

| Phase / Milestone | Scope | Status | PRs & Verification |
| :--- | :--- | :--- | :--- |
| **Phase 0 — Architecture & Host Audit** | ADRs (`001`–`003`), component responsibility matrix, risk register (`R-01`–`R-09`), Mermaid diagrams, `CLAUDE.md`, non-destructive host & FFmpeg `h264_qsv` audit (`scripts/verify_host_env.py`) | **Complete** | PR #1 · Reconciled & AST-boundary checked |
| **Phase 1 — Core Data, Queue, Approvals & Storage** | `uv` + frozen `uv.lock`, fail-fast Pydantic settings (`DatabaseSettings`, `PlatformSettings`), `safe_resolve_path`, cycle-safe post-traceback secret redactor (`core/logging.py`), hashed-DSN cached SQLAlchemy 2.0 pools, 15 PostgreSQL 16 tables with composite `(workspace_id, ...)` FKs & `CHECK` constraints, Alembic `001`–`003`, `PostgresJobQueue` (`FOR UPDATE SKIP LOCKED`, `clock_timestamp()`, `Worker -> Job` lock ordering, fencing tokens, jittered CSPRNG backoff, cancellation-safe Unit-of-Work), `ApprovalService` (`v2` HMAC-SHA256 with `approval_id`, `signing_key_id`, microsecond UTC `signed_at`, key rotation keyring, entropy floor, mandatory reviewer allowlist), create-only checksummed `S3MinioStorageAdapter` (single-PUT + multipart + abort cleanup) & `LocalObjectStorageAdapter` (hardlink immutability, intra-root symlink defense, signed URLs), `ProductionPackageV1` / `AssetManifestV1` contracts | **Complete (Hardened)** | PRs #1–#3, #7 · Green in CI (`ruff`, `mypy --strict`, unit/security, live PG16 + S3/Silo) |
| **Phase 2 — AI Provider Infrastructure & Budgets** | Two-phase ACID `BudgetPolicyEnforcer` (`SELECT ... FROM workspaces FOR UPDATE`, strict idempotent `RESERVED -> SETTLED / FAILED_ZERO_COST / TIMEOUT_UNRECONCILED` state machine, `reconcile_stale_reservations`, fail-closed `ALLOW_PAID_INFERENCE=false` & `$0.00` defaults) + `InMemoryBudgetPolicyEnforcer`, `config/model_profiles.yaml`, `LLMProviderPort` & `StructuredLLMGeneratorPort`, `StructuredLLMService` (`JSONDecoder.raw_decode`, bounded schema repair, fallback cost accumulation, `v2` isolated `FileLLMCache`), `GeminiLLMProvider` (header auth, 2 MiB response cap), `OpenAICompatLLMProvider`, `DeterministicMockLLMProvider`, `scripts/benchmark_llm.py` | **Complete (Hardened)** | PRs #4, #7 · Green in CI (unit tests + live PG16 concurrent budget race & sweeper tests) |
| **Phase 3 — Fiction Engine & Story Bible** | Relational Story Bible SQLAlchemy 2.0 models (`story_series`, `story_characters`, `story_episodes`, `story_facts`, `character_knowledge_states` with Episode-0 baseline knowledge, `story_timeline_events`), Alembic Migration `002_fiction_story_bible` + `003_audit_hardening`, `PostgresStoryBibleRepository` & `InMemoryStoryBibleRepository`, two-stage continuity gate (`DeterministicContinuityValidator` for scene-ordered epistemic leaks, character life-state/flashbacks, hook bounds, AI cliché blocklist, pacing + optional `NarrativeContinuityCritic`), `FictionEngine` (`MAX_SCRIPT_REVISIONS=2`, `ProductionPackageV1` compiler), zero-DB `scripts/demo_fiction_episode.py` | **Complete (Hardened)** | PRs #5, #7 · Green in CI (unit + live PG16 Story Bible & composite FK tests) |
| **Milestone M2 & PR #9 — Control Plane & Security Hardening** | `WorkerRegistryService` (256-bit salted `scrypt` bearer tokens, `FOR SHARE`/`FOR UPDATE` serialized auth, explicit status policy blocking direct unquarantine, atomic `unquarantine_worker_with_token_rotation()`, irreversible `permanently_revoke_worker()`, `clock_timestamp()` stale-worker reaping, staged declared vs. verified capabilities), `ProductionRunLifecycleService` (explicit state machine, mandatory cryptographic HMAC verification with zero bypass parameter, automatic approval invalidation on rework, receipt-gated idempotent `record_publication()` blocking generic `PUBLISHED`), `bind_log_context` telemetry + inline KV/`scrypt$` redaction + `jobs.last_error` scrubbing, `PlatformContainer` composition root (`runtime/container.py`) blocking mock injection outside `development` | **Complete & Audited** | PRs #8, #9 · Green in CI (multi-threaded PG16 auth/quarantine/rotation/reaper races + cryptographic approval matrix) |
| **Phase 4A & 4B — Deterministic Media Pipeline & Worker Runtime** | Media ports (`ports/media.py`), zero-cost stdlib adapters (`SyntheticTTSAdapter`, `ProportionalAlignmentAdapter`, `SyntheticVisualAdapter`, `SyntheticBGMAdapter`) + local AI adapters (`PiperTTSAdapter`, `KokoroOnnxTTSAdapter`, `FasterWhisperAlignmentAdapter`), `ScenePlanner` & zero-drift `resolve_scene_timings` / `compute_xfade_offsets`, sanitized `.ass` subtitle compiler (`MarginV >= 420`, zero `drawtext`), two-pass `-14 LUFS` EBU R128 sidechain `FFmpegAudioMixer`, 9:16 1080×1920 `FFmpegRenderer` (`h264_qsv` primary → `libx264` fallback, `shell=False`), `TechnicalQAGate` (`ffprobe`, `< 100ms` A/V sync, `ebur128`, `blackdetect`, `silencedetect`), `MediaProductionPipeline` (`AssetManifestV1` + content-addressed uploads), `worker/probe.py` (FFmpeg 4–7+ hardware prober), `MediaRenderWorker` (`worker/runtime.py` with disk admission guard, authenticated claims, background lease heartbeat/cancel thread, atomic UoW `Artifact` + `complete_job_in_session` + `AWAITING_APPROVAL` commit, guaranteed scratch cleanup), `scripts/demo_render_short.py`, `scripts/run_media_worker.py` | **Complete** | PRs #10, #11 · Green in CI (live PG16 + S3/Silo + FFmpeg end-to-end render, stale-lease rollback & approval handoff) |
| **Phase 5 — Human Approval Console** | FastAPI + Jinja2 + HTMX reviewer web UI (`src/media_platform/web/`): reviewer auth mapped to `AUTHORIZED_REVIEWERS`, CSRF protection, pending `AWAITING_APPROVAL` queue, short-lived presigned MP4 preview, full `PublishBundle` display, approve/reject wired directly to `ApprovalService` & `ProductionRunLifecycleService`, audit log viewer | **Next** | Planned (Milestone M4) |
| **Phase 6 — Official Social Publishing & Analytics** | Alembic Migration `004_publishing_and_analytics` (`publication_records`, `analytics_snapshots`, encrypted Control-Plane OAuth store), official YouTube Data API v3 (`videos.insert` resumable upload, `containsSyntheticMedia=True`, 10k/day quota guard) & Instagram Graph API publishers, crash-safe upload reconciliation, observed-only analytics poller | **Planned** | Planned (Milestone M5) |
| **Phases 7–13 — Operations, Trend Engine & Measured Scale** | Daily batch scheduler (3–5 Shorts/day), scratch/S3 GC, retention diagnostics → Trend Engine (`ProductionPackageV1`) → Control Plane HTTP Worker API (multi-laptop without worker DB credentials) → Prometheus/Grafana, `FORCE RLS`, KMS, React portal, and Redis/K8s/Rust only when measured telemetry crosses gate thresholds | **Gate-Controlled** | Per `ADR-003` (Milestone M6) |

---

## Five-Plane Modular Monolith Architecture

All cross-plane import boundaries (both absolute and relative imports) are enforced automatically on every PR by `tests/unit/test_architecture_boundaries.py`:

1. **Control Plane (`src/media_platform/control/`, future `web/`):** KIOSK deterministic supervisor — two-phase budget enforcement (`budget.py`), PostgreSQL DB-clock job leases & fencing tokens (`job_queue.py`), serialized worker registry & quarantine recovery (`workers.py`), cryptographic `v2` HMAC approval signing & verification (`approvals.py`), and explicit `ProductionRun` lifecycle + publication receipt gating (`runs.py`). Forbidden from importing `adapters/`, `engines/`, `production/`, `runtime/`, or `worker/`.
2. **Content Plane (`src/media_platform/engines/`, `contracts/`):** Pluggable narrative & creative engines (`engines/fiction/` today, `TrendEngine` in Phase 9) that emit **only** the versioned, engine-agnostic `ProductionPackageV1` contract (`contracts/production_package.py`). Zero imports from `production/`, `adapters/`, `runtime/`, or `worker/`.
3. **Production Plane (`src/media_platform/production/`):** Shared deterministic media factory consuming strictly `ProductionPackageV1` and emitting verified 9:16 MP4s, `TechnicalQAReport`s, and `AssetManifestV1` provenance manifests (`contracts/asset_manifest.py`). Zero imports from `engines/`, `adapters/`, `runtime/`, or `worker/`.
4. **Data Plane (`src/media_platform/db/`):** PostgreSQL 16 relational system of record (SQLite permanently banned per `ADR-002`) with composite tenant foreign keys, `CHECK` constraints, `updated_at` triggers, hashed-DSN pooled engines (`session.py`), and reversible Alembic migrations (`001`–`003`).
5. **External Integration Plane (`src/media_platform/ports/`, `adapters/`):** Typed Python `Protocol` interfaces (`ports/llm.py`, `ports/media.py`, `ports/queue.py`, `ports/storage.py`) and concrete swappable adapters (`adapters/llm/`, `adapters/media/`, `adapters/storage/`, future `adapters/publishers/`). `ports/` and `contracts/` have zero downward imports into `adapters/`, `db/`, `control/`, `engines/`, or `production/`.

*Edge Topologies (Not Extra Architectural Planes):*
- **Composition Root (`src/media_platform/runtime/container.py`):** Assembles settings, DB pools, storage, control services, LLM adapters, and engines at the application edge. Lower planes are strictly forbidden from importing `runtime/`.
- **Execution Worker Runtime (`src/media_platform/worker/`):** Hosts hardware capability probing (`probe.py`) and the `MediaRenderWorker` polling loop (`runtime.py`) executing Control-dispatched Production jobs. Strictly forbidden from importing `web/`.

### End-to-End Pipeline Flow

```text
[Content Plane: FictionEngine]
   Story Bible (PostgreSQL 16) + Deterministic Continuity Gate (epistemic leaks, deaths, clichés)
        │ emits ProductionPackageV1 (canonical SHA-256)
        ▼
[Control Plane: PostgresJobQueue + WorkerRegistry + ProductionRunLifecycle]
   Authenticated Worker (scrypt token, FOR UPDATE) claims RENDER_SHORT via SKIP LOCKED + fencing_token
        │
        ▼
[Execution Runtime + Production Plane: MediaRenderWorker -> MediaProductionPipeline]
   ScenePlanner (0ms drift math) -> TTS (Synthetic/Piper/Kokoro) -> Alignment (Proportional/Whisper)
   -> Sanitized .ass Subtitles (MarginV >= 420) -> Visuals -> Two-Pass -14 LUFS Audio Mix
   -> FFmpeg 9:16 Render (h264_qsv -> libx264, shell=False) -> ffprobe/ebur128/black/silence QA Gate
   -> Content-Addressed S3/Local Upload (MP4 + AssetManifestV1 + QA Report)
   -> Atomic UoW Commit (complete_job_in_session + Artifact rows + Run -> AWAITING_APPROVAL)
        │
        ▼
[Control Plane: ApprovalService (Phase 5 Web UI Next)]
   Human Review -> v2 HMAC-SHA256 ApprovalRecord (binds approval_id, signing_key_id, MP4 & PublishBundle SHA-256)
        │ Rework invalidates prior approvals automatically
        ▼
[Future Phase 6 Publishers]
   record_publication() requires verified HMAC Approval + live MP4 hash + external PublicationReceipt -> PUBLISHED
```

---

## Hard Security, Budget & Reliability Guarantees

- **Zero Silent Spend:** `ALLOW_PAID_INFERENCE=false`, `DAILY_BUDGET_USD=0.00`, and `PER_JOB_MAX_COST_USD=0.00` by default. Paid calls require an ACID `SELECT ... FROM workspaces FOR UPDATE` pre-socket reservation (`RESERVED -> SETTLED / FAILED_ZERO_COST / TIMEOUT_UNRECONCILED`), fail closed on unknown pricing, and conservatively lock timeouts & orphaned holds (`reconcile_stale_reservations`).
- **Cryptographic Approval Lock (Zero Bypass):** Transitioning a `ProductionRun` to `APPROVED` or `PUBLISHED` unconditionally verifies a signed `ApprovalRecord` via `ApprovalService` (HMAC-SHA256 `v2` over `approval_id`, `signing_key_id`, microsecond UTC `signed_at`, workspace, run, artifact, stored `Artifact.sha256_hash`, and Unicode-NFC `PublishBundle` digest). Any rework transition atomically invalidates active approvals. Generic `transition_run(..., PUBLISHED)` is blocked in favor of receipt-gated `record_publication()`.
- **Serialized Worker Auth & Quarantine Recovery:** Worker bearer tokens are 256-bit random values stored as salted `scrypt` hashes (`<= 128` chars) verified in constant time under `Worker FOR SHARE`/`FOR UPDATE` row locks. Quarantined workers cannot be directly re-enabled—recovery requires atomic `unquarantine_worker_with_token_rotation()`, and decommissioned hosts can be irreversibly revoked via `permanently_revoke_worker()`. Worker heartbeats report `declared_capabilities` without escalating Control-Plane verified `worker.capabilities`.
- **Deadlock-Free Distributed Queue:** Global `Worker -> Job` lock acquisition order across all queue and registry methods, PostgreSQL `clock_timestamp()` lease expiration checks, monotonic `fencing_token` enforcement inside atomic `*_in_session()` Unit-of-Work transactions, canonical payload collision checks on `(workspace_id, job_type, idempotency_key)`, and cancellation-safe rollback.
- **Zero Shell Injection & Safe Media Rendering:** `shell=True` and `os.system()` are banned (`ruff S602/S605` + AST security tests in `tests/security/test_production_safety.py`). LLM text is never interpolated into FFmpeg `drawtext`; all captions are stripped of ASS override tags/control bytes and burned via relative `.ass` files.
- **Path, Storage & Secret Hygiene:** `safe_resolve_path()` blocks traversal, absolute paths, NTFS streams, symlinks, and Windows reserved device names; storage adapters enforce content-addressed immutable create-only uploads (`IfNoneMatch="*"` / hardlink), `fsync`, and atomic `replace()`; `_redact_secrets` runs post-traceback to scrub DB URLs, Bearer/Basic/API headers, inline `password=`/`token=` pairs, and `scrypt$` hashes while preserving `fencing_token` and LLM token counts.

---

## Repository Layout

```text
.
├── .github/workflows/ci.yml        # Active CI: Ruff, Mypy --strict, Unit/Security, PG16 + Silo + Alembic + FFmpeg
├── config/
│   └── model_profiles.yaml         # Explicit LLM profile registry, micro-USD pricing & fallback chains
├── docker/
│   └── docker-compose.infra.yml    # Localhost-only (127.0.0.1) postgres:16.4-alpine + pgsty/silo S3 server
├── docs/
│   ├── README.md                   # Documentation & audit index
│   ├── architecture/               # ADRs 001–003, component matrix, risk register, Mermaid system diagrams
│   ├── audit/                      # ENGINEERING_AUDIT.md, FINDINGS.md, REMEDIATION_ROADMAP.md, TEST_RESULTS.md
│   └── ci/github-actions-ci.yml    # Canonical CI workflow template
├── scripts/
│   ├── verify_host_env.py          # Non-destructive host hardware & FFmpeg h264_qsv audit
│   ├── bootstrap.ps1 / .sh         # Local environment & Docker Data Plane bootstrap
│   ├── benchmark_llm.py            # Zero-cost Phase 2 structured LLM + FileLLMCache benchmark CLI
│   ├── demo_fiction_episode.py     # Zero-DB Phase 3 Fiction Engine epistemic leak & auto-repair CLI demo
│   ├── demo_render_short.py        # Zero-DB $0.00 Phase 4A CLI rendering a real playable 9:16 MP4 Short
│   └── run_media_worker.py         # Phase 4B local MediaRenderWorker daemon CLI (synthetic/Piper/Kokoro/Whisper)
├── src/media_platform/
│   ├── core/                       # Fail-fast Pydantic settings, path safety, cycle-safe log redaction, errors
│   ├── contracts/                  # ProductionPackageV1 & AssetManifestV1 canonical JSON schemas
│   ├── ports/                      # LLM, media (TTS/alignment/visual/BGM), queue, and storage Protocols
│   ├── db/
│   │   ├── session.py              # Hashed-DSN cached SQLAlchemy 2.0 pools & session_scope()
│   │   ├── models/                 # core.py (9 tables) & fiction.py (6 Story Bible tables)
│   │   └── migrations/versions/    # 001_initial_core, 002_fiction_story_bible, 003_audit_hardening
│   ├── control/                    # budget.py, job_queue.py, approvals.py, workers.py, runs.py
│   ├── adapters/
│   │   ├── llm/                    # Gemini, OpenAI-compat, deterministic mock, FileLLMCache, StructuredLLMService
│   │   ├── media/                  # synthetic.py, piper_tts.py, kokoro_tts.py, whisper_aligner.py
│   │   └── storage/                # S3MinioStorageAdapter (single-PUT & multipart) + LocalObjectStorageAdapter
│   ├── engines/fiction/            # Story Bible repos (PG16 + in-memory), continuity validator, FictionEngine
│   ├── production/                 # planner.py, subtitles.py, audio.py, renderer.py, qa.py, pipeline.py, schemas.py
│   ├── worker/                     # probe.py (hardware prober) & runtime.py (MediaRenderWorker loop)
│   └── runtime/                    # container.py (PlatformContainer composition root)
└── tests/
    ├── unit/                       # Boundaries, config, runtime container, budget, queue SQL, workers, runs, LLM, fiction, production, worker probe
    ├── security/                   # Approval HMAC lock, path safety, log redaction, storage safety, production shell/drawtext AST checks
    └── integration/                # Live PG16 migrations/FKs, queue/budget/worker/approval concurrency, Story Bible, S3/Silo, FFmpeg pipeline & worker E2E
```

---

## Database Schema & Migrations (PostgreSQL 16)

All 15 tables enforce composite tenant foreign keys (`(workspace_id, id)`, `(workspace_id, production_run_id, id)`, `(workspace_id, series_id, id)`) and `CHECK` constraints, tested end-to-end with `alembic upgrade head -> downgrade base -> upgrade head` and zero ORM drift (`compare_metadata`):

- **`001_initial_core` (9 tables):** `workspaces`, `channels`, `workers`, `production_runs`, `jobs`, `artifacts`, `approval_records`, `model_usage_ledger`, `audit_events` + `trg_production_runs_updated_at`.
- **`002_fiction_story_bible` (6 tables):** `story_series`, `story_characters`, `story_episodes`, `story_facts`, `character_knowledge_states`, `story_timeline_events` + `updated_at` triggers.
- **`003_audit_hardening`:** Adds `approval_records.signing_key_id` & `signature_version` (`v1`/`v2`), `story_episodes.featured_characters_json` & `facts_to_reveal_json`, and `learned_in_episode_num >= 0` for Episode-0 baseline knowledge.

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

# 4. Run static analysis, strict typing, architecture boundaries, unit & security suites (zero DB/Docker)
uv run --active ruff check src tests scripts
uv run --active mypy src
uv run --active pytest tests/unit tests/security -v -rs

# 5. Run zero-DB, $0.00 CLI demos (Phases 2, 3, and 4A — produces a real playable 9:16 MP4!)
uv run --active python scripts/benchmark_llm.py --profile mock_dev --runs 3
uv run --active python scripts/demo_fiction_episode.py
uv run --active python scripts/demo_render_short.py
```

### Live PostgreSQL 16 + S3/Silo + FFmpeg Integration Suite & Local Worker

```powershell
# Start localhost-only Postgres 16.4 + Silo (S3-compatible) and verify migrations 001–003
.\scripts\bootstrap.ps1
uv run --active alembic upgrade head
uv run --active alembic downgrade base
uv run --active alembic upgrade head

# Run full live PostgreSQL 16, S3/Silo, and FFmpeg integration tests
$env:RUN_INTEGRATION_TESTS="1"
$env:TEST_DATABASE_URL="postgresql+psycopg://media_user:change_me_local_dev_only@127.0.0.1:5432/media_platform"
uv run --active pytest tests/integration -v -rs

# Run the Phase 4B local render worker for one job (supports --tts synthetic|piper|kokoro and --aligner proportional|whisper)
uv run --active python scripts/run_media_worker.py --once --tts synthetic --aligner proportional
```

### Quickstart (Linux / macOS)

```bash
python3 scripts/verify_host_env.py
bash scripts/bootstrap.sh
uv sync --frozen --dev
uv run ruff check src tests scripts
uv run mypy src
uv run pytest tests/unit tests/security -v -rs
uv run python scripts/demo_render_short.py --no-qsv
RUN_INTEGRATION_TESTS=1 uv run pytest tests/integration -v -rs
```

---

## CI/CD Pipeline (`.github/workflows/ci.yml`)

Every pull request and push to `main` runs two least-privilege (`permissions: contents: read`) jobs on `ubuntu-latest`:

1. **Lint, Type Check, Unit & Security Tests:** Enforces committed `uv.lock` (`uv sync --frozen --dev`), `ruff check src tests scripts` (including Bandit `S` & `PTH` rules), `mypy --strict` across `src/`, and `pytest tests/unit tests/security`.
2. **Integration Tests (PostgreSQL 16 + S3/Silo + Alembic + FFmpeg):** Installs `ffmpeg` and `fonts-dejavu-core`, boots `postgres:16.4-alpine` + `pgsty/silo:latest` via Docker Compose, verifies the full Alembic `upgrade head -> downgrade base -> upgrade head` round-trip, runs `pytest tests/integration` with JUnit XML verification that **fails CI if any integration test is silently skipped**, and tears down volumes cleanly.

---

## Documentation & Audit Records

See [`docs/README.md`](docs/README.md) for the complete index, including:
- [`CLAUDE.md`](CLAUDE.md) — Non-negotiable engineering, security, and boundary guardrails.
- [`docs/architecture/`](docs/architecture/) — ADRs `001`–`003`, component matrix, risk register, and Mermaid system diagrams.
- [`docs/audit/`](docs/audit/) — Full adversarial audit report (`ENGINEERING_AUDIT.md`), findings register (`FINDINGS.md`, `AUD-01`–`AUD-20` & `PR9-01`–`PR9-10`), milestone roadmap (`REMEDIATION_ROADMAP.md`), and verification evidence (`TEST_RESULTS.md`).
