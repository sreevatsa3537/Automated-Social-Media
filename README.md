# Automated Social Media — Autonomous AI Media Platform

A proprietary **Python 3.12 modular monolith** (`src/media_platform/`) for autonomously generating, validating, rendering, reviewing, and publishing original serialized short-form vertical videos (**YouTube Shorts** and **Instagram Reels**).

Engineered across **five strict, AST-enforced architectural planes** backed by **PostgreSQL 16**, **S3-compatible object storage (Silo/MinIO/R2)**, and **deterministic FFmpeg rendering**, the platform runs cleanly on a single Windows 11 or Linux laptop today at **`$0.00` default spend** while preserving clean seams for multi-engine content generation, multi-laptop worker fleets, and eventual multi-tenant SaaS.

*Last updated: 2026-12-25 (`main` @ PR #12 + active PR #13 `fix/p0-real-visual-production`).*

---

## 1. Project Mission & End-to-End Automation Overview

The system transforms a serialized narrative (or future trend brief) into a publish-ready, technically audited, human-approved **1080×1920 (9:16) 30 fps H.264/AAC MP4** without manual video editing:

```text
[1. Content Plane: FictionEngine (engines/fiction/)]
   Relational Story Bible (PostgreSQL 16: series, characters, facts, epistemic knowledge, timeline)
   -> Stage 1 Zero-Token Continuity Gate (epistemic leaks, dead-character speech, hooks, clichés, pacing)
   -> Optional Stage 2 Narrative Critic (bounded MAX_SCRIPT_REVISIONS = 2)
   -> Emits immutable, canonical ProductionPackageV1 (SHA-256)
        │
        ▼
[2. Control Plane: KIOSK Supervisor (control/)]
   BudgetPolicyEnforcer (ACID FOR UPDATE reservations, ALLOW_PAID_INFERENCE=false default)
   -> ProductionRunLifecycleService (explicit state machine + strict package binding)
   -> PostgresJobQueue (FOR UPDATE SKIP LOCKED, DB clock_timestamp() leases, fencing_token)
   -> WorkerRegistryService (256-bit salted scrypt bearer tokens, declared vs. verified capabilities)
        │
        ▼
[3. Execution Runtime: MediaRenderWorker (worker/)]
   Disk Admission Guard -> Serialized Authenticated Claim -> Background Lease Heartbeat & Cancellation
   -> Strict ProductionRun <-> ProductionPackageV1 Binding (fail-closed on digest/workspace/channel/engine mismatch)
   -> Preflight ProductionDurationPolicy Check (before any TTS/network spend)
        │
        ▼
[4. Production Plane: MediaProductionPipeline (production/)]
   ScenePlanner (0 ms cumulative xfade drift math)
   -> TTS (Piper / Kokoro ONNX / test-only Synthetic) + Word Alignment (transcript-constrained faster-whisper / Proportional)
   -> Post-TTS Actual Duration Policy Revalidation
   -> Padded 48 kHz Voice Master + Mobile-Safe Sanitized .ass Subtitles (MarginV >= 420, zero drawtext)
   -> Real Scene-Specific Visual Footage (Pexels / Google Veo / fal.ai / Local Footage — NEVER silent synthetic fallback)
   -> Strict VisualAssetValidator (blocks placeholders, solid/geometric frames, frozen clips, duplicates, off-topic footage)
   -> 3-Frame/Scene Visual Contact Sheet PNG (visual_contact_sheet.png)
   -> Two-Pass EBU R128 (-14 LUFS) Sidechain-Ducked Audio Mix (FFmpegAudioMixer)
   -> 9:16 1080x1920 MP4 Render (h264_qsv primary -> libx264 fallback, shell=False, cooperative cancellation)
   -> Automated TechnicalQAGate (ffprobe, < 100 ms A/V sync, -14 +/- 1 LUFS, blackdetect, silencedetect)
   -> Independently Re-Hashed Content-Addressed S3/Local Uploads + AssetManifestV2 (full audio & visual provenance)
   -> Atomic Unit-of-Work Commit (complete_job_in_session + deterministic UUIDv5 Artifact rows + Run -> AWAITING_APPROVAL)
   -> Guaranteed Per-Attempt Scratch Cleanup + Retention-Safe ArtifactGarbageCollector
        │
        ▼
[5. Human Approval Gate: ApprovalService (Phase 5 Web Console Next)]
   Reviewer inspects MP4 + visual_contact_sheet.png + PublishBundle
   -> v2 HMAC-SHA256 ApprovalRecord (locks approval_id, signing_key_id, MP4 SHA-256, Unicode-NFC PublishBundle SHA-256)
   -> Any rework automatically invalidates prior approvals
        │
        ▼
[6. Official Publishing & Analytics (Phase 6 Planned)]
   YouTube Data API v3 + Instagram Graph API -> record_publication() requires verified HMAC approval + live MP4 hash + external receipt -> PUBLISHED
```

---

## 2. Implementation Status by Phase (as of 2026-12-25)

| Phase / Milestone | Scope Implemented | Status | PRs & Verification |
| :--- | :--- | :--- | :--- |
| **Phase 0 — Architecture & Host Audit** | ADRs (`001`–`003`), component responsibility matrix, risk register (`R-01`–`R-09`), Mermaid diagrams, `CLAUDE.md`, host & FFmpeg `h264_qsv` audit (`scripts/verify_host_env.py`) | **Complete** | PR #1 · Reconciled & AST-verified |
| **Phase 1 — Core Data, Queue, Approvals & Storage** | `uv` + frozen `uv.lock`, fail-fast Pydantic settings, `safe_resolve_path`, cycle-safe post-traceback log redaction (`core/logging.py`), hashed-DSN pooled SQLAlchemy 2.0 engines, 15 PostgreSQL 16 tables with composite `(workspace_id, ...)` FKs & `CHECK` constraints, Alembic `001`–`003`, `PostgresJobQueue` (`FOR UPDATE SKIP LOCKED`, `clock_timestamp()`, `Worker -> Job` lock ordering, fencing tokens, jittered CSPRNG backoff, cancellation-safe UoW), `ApprovalService` (`v2` HMAC-SHA256 with key rotation & mandatory reviewer allowlist), create-only checksummed `S3MinioStorageAdapter` (single-PUT + multipart) & `LocalObjectStorageAdapter`, `ProductionPackageV1` / `AssetManifestV1` | **Complete (Hardened)** | PRs #1–#3, #7 · Green in CI |
| **Phase 2 — AI Provider Infrastructure & Budgets** | Two-phase ACID `BudgetPolicyEnforcer` (`SELECT ... FROM workspaces FOR UPDATE`, `RESERVED -> SETTLED / FAILED_ZERO_COST / TIMEOUT_UNRECONCILED`, `reconcile_stale_reservations`, fail-closed `ALLOW_PAID_INFERENCE=false` & `$0.00` defaults) + `InMemoryBudgetPolicyEnforcer`, `config/model_profiles.yaml`, `LLMProviderPort` & `StructuredLLMGeneratorPort`, `StructuredLLMService` (`JSONDecoder.raw_decode`, bounded schema repair, fallback cost accumulation, `v2` isolated `FileLLMCache`), `GeminiLLMProvider` (header auth, 2 MiB cap), `OpenAICompatLLMProvider`, `DeterministicMockLLMProvider`, `scripts/benchmark_llm.py` | **Complete (Hardened)** | PRs #4, #7 · Green in CI |
| **Phase 3 — Fiction Engine & Story Bible** | Relational Story Bible models (`story_series`, `story_characters`, `story_episodes`, `story_facts`, `character_knowledge_states` with Episode-0 baseline knowledge, `story_timeline_events`), Alembic `002` + `003`, `PostgresStoryBibleRepository` & `InMemoryStoryBibleRepository`, two-stage continuity gate (`DeterministicContinuityValidator` + optional `NarrativeContinuityCritic`), `FictionEngine` (`MAX_SCRIPT_REVISIONS=2`, `ProductionPackageV1` compiler), `scripts/demo_fiction_episode.py` | **Complete (Hardened)** | PRs #5, #7 · Green in CI |
| **Milestone M2 & PR #9 — Control Plane Hardening** | `WorkerRegistryService` (256-bit salted `scrypt` bearer tokens, serialized `FOR SHARE`/`FOR UPDATE` auth, atomic `unquarantine_worker_with_token_rotation()`, irreversible `permanently_revoke_worker()`, `clock_timestamp()` stale-worker reaping, staged declared vs. verified capabilities), `ProductionRunLifecycleService` (mandatory zero-bypass HMAC verification, automatic rework approval invalidation, receipt-gated `record_publication()`), `bind_log_context` + deep redaction, `PlatformContainer` composition root blocking mocks outside `development` | **Complete & Audited** | PRs #8, #9 · Green in CI |
| **Phase 4A, 4B & 4B.1 — Media Pipeline, Worker & Provenance Hardening** | Media ports (`ports/media.py`), local neural adapters (`PiperTTSAdapter`, `KokoroOnnxTTSAdapter`, transcript-constrained `FasterWhisperAlignmentAdapter`) + test-only deterministic adapters, `ScenePlanner` + zero-drift `resolve_scene_timings`, centralized `ProductionDurationPolicy` (preflight + post-TTS), cooperative `CancellationToken` & `run_cancellable_subprocess`, sanitized `.ass` subtitles (`MarginV >= 420`), bitexact two-pass `-14 LUFS` `FFmpegAudioMixer`, `FFmpegRenderer` (`h264_qsv` -> `libx264`), `TechnicalQAGate`, **`AssetManifestV2`** (full `voice_master` & `mixed_audio` provenance + deterministic UUIDv5 artifact IDs), `MediaRenderWorker` (strict `ProductionRun` binding, memory-bounded `run_forever()`, scratch cleanup), retention-safe `ArtifactGarbageCollector`, `scripts/smoke_test_local_models.py` | **Complete (Merged)** | PRs #10, #11, #12 · Green in CI |
| **P0 Real Visual Production Layer** | `VisualProviderSettings`, `SceneVisualPromptSpec` & `build_scene_visual_prompt()`, multi-provider real video adapters (`PexelsVideoAdapter`, `GeminiVeoVideoAdapter`, `FalVideoAdapter`, `LocalFootageDirectoryAdapter`), fail-closed `build_visual_adapter()`, strict pre-render `VisualAssetValidator` (blocks `is_placeholder`, solid frames, geometric bands, static clips, duplicates, off-topic metadata), 3-frame/scene `generate_visual_contact_sheet()`, live video-clip ingestion in `FFmpegRenderer`, `scripts/run_real_visual_acceptance.py` | **In Review (PR #13)** | PR #13 (`fix/p0-real-visual-production`): Lint/Mypy/Unit/Security green; live integration & 3-scene real-footage visual acceptance pending verification |
| **Phase 5 — Human Approval Console** | FastAPI + Jinja2 + HTMX reviewer web UI (`src/media_platform/web/`): reviewer auth mapped to `AUTHORIZED_REVIEWERS`, CSRF protection, pending `AWAITING_APPROVAL` queue, short-lived presigned MP4 & contact-sheet preview, full `PublishBundle` display, approve/reject wired to `ApprovalService` & `ProductionRunLifecycleService`, audit log viewer | **Next** | Planned (Milestone M4) |
| **Phase 6 — Official Social Publishing & Analytics** | Alembic `004_publishing_and_analytics` (`publication_records`, `analytics_snapshots`, encrypted Control-Plane OAuth store), official YouTube Data API v3 (`videos.insert` resumable upload, `containsSyntheticMedia=True`, 10k/day quota guard) & Instagram Graph API publishers, crash-safe upload reconciliation, analytics poller | **Planned** | Planned (Milestone M5) |
| **Phases 7–13 — Operations, Trend Engine & Scale** | Daily batch scheduler (3–5 Shorts/day), scheduled GC, retention diagnostics -> Trend Engine (`ProductionPackageV1`) -> Control Plane HTTP Worker API -> Prometheus/Grafana, `FORCE RLS`, KMS, React portal, and Redis/K8s/Rust only when measured bottlenecks cross ADR-003 gates | **Gate-Controlled** | Per `ADR-003` (Milestone M6) |

---

## 3. Five-Plane Modular Monolith Architecture

All absolute and relative cross-plane imports are **automatically enforced on every commit** by `tests/unit/test_architecture_boundaries.py`:

1. **Control Plane (`src/media_platform/control/`, future `web/`):** KIOSK deterministic supervisor (`budget.py`, `job_queue.py`, `approvals.py`, `workers.py`, `runs.py`, `storage_gc.py`). *Forbidden from importing `adapters/`, `engines/`, `production/`, `runtime/`, or `worker/`.*
2. **Content Plane (`src/media_platform/engines/`, `contracts/`):** Pluggable narrative/content engines (`engines/fiction/` today; `engines/trend/` in Phase 9) emitting **only** `ProductionPackageV1`. *Forbidden from importing `production/`, `adapters/`, `runtime/`, or `worker/`.*
3. **Production Plane (`src/media_platform/production/`):** Shared deterministic media factory (`planner.py`, `policy.py`, `cancellation.py`, `subtitles.py`, `audio.py`, `visual_validation.py`, `renderer.py`, `qa.py`, `pipeline.py`, `schemas.py`) consuming only `ProductionPackageV1` and emitting verified MP4s, contact sheets, `TechnicalQAReport`, and `AssetManifestV2`. *Forbidden from importing `engines/`, `adapters/`, `runtime/`, or `worker/`.*
4. **Data Plane (`src/media_platform/db/`):** PostgreSQL 16 relational system of record (SQLite permanently banned per `ADR-002`) with composite tenant FKs, `CHECK` constraints, `updated_at` triggers, hashed-DSN pooled engines (`session.py`), and reversible Alembic migrations (`001`–`003`). *Forbidden from importing `adapters/`, `control/`, `engines/`, `production/`, `runtime/`, or `worker/`.*
5. **External Integration Plane (`src/media_platform/ports/`, `adapters/`):** Typed Python `Protocol` contracts (`ports/llm.py`, `ports/media.py`, `ports/queue.py`, `ports/storage.py`) and swappable vendor adapters (`adapters/llm/`, `adapters/media/`, `adapters/storage/`). `ports/` and `contracts/` have zero downward imports; `adapters/` never imports `control/`, `db/`, `engines/`, `production/`, `runtime/`, or `worker/`.

**Edge Topologies (Not Extra Architectural Planes):**
- **Composition Root (`src/media_platform/runtime/container.py`):** Assembles settings, DB pools, storage, control services, LLM providers, and engines at process startup. Lower planes may never import `runtime/`.
- **Execution Worker Runtime (`src/media_platform/worker/`):** Hardware capability prober (`probe.py`) and single-laptop `MediaRenderWorker` polling loop (`runtime.py`). Never imports `web/`.

---

## 4. Complete Repository & Module Map

```text
.
├── .claude/skills/                    # Autonomous agent skills (architecture, ops, CI gates, phase playbooks)
├── .github/workflows/ci.yml           # Active CI: Ruff, Mypy --strict, Unit/Security, PG16 + Silo + Alembic + FFmpeg
├── CLAUDE.md                          # Root agent & contributor guardrail specification
├── README.md                          # This master project reference
├── config/
│   └── model_profiles.yaml            # Explicit LLM profile registry, micro-USD pricing & fallback chains
├── docker/
│   └── docker-compose.infra.yml       # Localhost-only (127.0.0.1) postgres:16.4-alpine + pgsty/silo S3 server
├── docs/
│   ├── README.md                      # Documentation & audit index
│   ├── architecture/                  # ADRs 001–003, component matrix, risk register, Mermaid system diagrams
│   ├── audit/                         # ENGINEERING_AUDIT.md, FINDINGS.md, REMEDIATION_ROADMAP.md, TEST_RESULTS.md
│   ├── ci/github-actions-ci.yml       # Canonical CI workflow template
│   └── guides/
│       ├── local_media_models.md      # Piper, Kokoro ONNX, and faster-whisper local installation guide
│       └── visual_providers.md        # Pexels ($0.00), Veo, fal.ai, and local_footage setup & cost guide
├── scripts/
│   ├── verify_host_env.py             # Non-destructive host hardware & FFmpeg h264_qsv audit
│   ├── bootstrap.ps1 / .sh            # Local .venv & Docker Data Plane bootstrap
│   ├── benchmark_llm.py               # Zero-cost Phase 2 structured LLM + FileLLMCache benchmark CLI
│   ├── demo_fiction_episode.py        # Zero-DB Phase 3 Fiction Engine epistemic leak & auto-repair CLI demo
│   ├── demo_render_short.py           # Zero-DB CLI rendering a 9:16 MP4 with real configured visual footage
│   ├── run_real_visual_acceptance.py  # P0 3-scene real-footage acceptance runner (clock, brass filings, cellar latch)
│   ├── run_media_worker.py            # Production MediaRenderWorker daemon CLI (real visuals mandatory)
│   └── smoke_test_local_models.py     # On-demand local Piper / Kokoro ONNX / faster-whisper smoke test CLI
├── src/media_platform/
│   ├── core/                          # config.py, visual_config.py, logging.py (secret redaction), errors.py
│   ├── contracts/                     # production_package.py (V1), asset_manifest.py (V1 + V2 + UUIDv5 helper)
│   ├── ports/                         # llm.py, media.py (prompt builder + video DTOs), queue.py, storage.py
│   ├── db/
│   │   ├── session.py                 # Hashed-DSN cached SQLAlchemy 2.0 pools & session_scope()
│   │   ├── models/                    # core.py (9 tables) & fiction.py (6 Story Bible tables)
│   │   └── migrations/versions/       # 001_initial_core, 002_fiction_story_bible, 003_audit_hardening
│   ├── control/                       # budget.py, job_queue.py, approvals.py, workers.py, runs.py, storage_gc.py
│   ├── adapters/
│   │   ├── llm/                       # gemini_provider.py, openai_compat_provider.py, mock_provider.py, cache.py, structured.py
│   │   ├── media/                     # visual_providers.py, piper_tts.py, kokoro_tts.py, whisper_aligner.py, synthetic.py (test-only)
│   │   └── storage/                   # s3_minio.py (create-only single/multipart) & local_fs.py (hardlink + signed URLs)
│   ├── engines/fiction/               # story_bible.py, validator.py, engine.py, schemas.py
│   ├── production/                    # planner.py, policy.py, cancellation.py, subtitles.py, audio.py, visual_validation.py, renderer.py, qa.py, pipeline.py, schemas.py
│   ├── worker/                        # probe.py (FFmpeg 4–7+ hardware prober) & runtime.py (MediaRenderWorker)
│   └── runtime/                       # container.py (PlatformContainer composition root)
└── tests/
    ├── unit/                          # Boundaries, config, container, budget, queue, workers, runs, LLM, fiction, adapters, production, probe
    ├── security/                      # Approval HMAC lock, path safety, log redaction, storage immutability, shell/drawtext AST checks
    └── integration/                   # Live PG16 migrations/FKs, concurrency races, Story Bible, S3/Silo, FFmpeg real-video & worker E2E, orphan GC
```

---

## 5. Configuration & Environment Variables (`.env`)

Copy `.env.example` to `.env` (never commit `.env`). All credentials use `pydantic.SecretStr` and are redacted recursively from logs and tracebacks.

| Category | Variable | Default | Purpose / Security Rule |
| :--- | :--- | :--- | :--- |
| **Core & DB** | `APP_ENV` | `development` | `development` \| `staging` \| `production`. Staging/prod reject placeholder secrets, local storage, mocks, and `--trust-local-probe`. |
| | `DATABASE_URL` | *(required)* | PostgreSQL 16 DSN (`postgresql+psycopg://...`). SQLite is permanently rejected. |
| | `SCRATCH_DIR` / `MODEL_CACHE_DIR` | `./scratch` / `./.cache/models` | Local temporary render scratch (auto-cleaned) and gitignored model weights. |
| **Object Storage** | `STORAGE_BACKEND` | `s3` | `s3` (Silo/MinIO/R2/AWS) or `local` (forbidden outside `development`). |
| | `S3_ENDPOINT_URL`, `S3_REGION`, `S3_BUCKET` | `http://127.0.0.1:9000`, `us-east-1`, `media-artifacts` | S3-compatible endpoint and bucket (`ensure_bucket()` auto-creates locally). |
| | `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | *(required for `s3`)* | Must not contain placeholder markers in staging/production. |
| **Budget & Safety** | `ALLOW_PAID_INFERENCE` | `false` | **Must** be `true` to invoke paid LLM profiles or paid video APIs (`veo`, `fal`). |
| | `DAILY_BUDGET_USD` / `PER_JOB_MAX_COST_USD` | `0.00` / `0.00` | Hard PostgreSQL two-phase reservation ceilings per workspace/job. |
| **Approvals** | `APPROVAL_SIGNING_KEY` | *(required in staging/prod)* | Control-Plane-only HMAC-SHA256 key (`>= 32` chars, high entropy, no edge whitespace). Never provisioned to workers. |
| | `AUTHORIZED_REVIEWERS` | `[]` | Comma-separated or JSON list of allowed reviewer IDs (non-empty required in staging/prod). |
| **LLM Providers** | `GEMINI_API_KEY` | *(optional)* | Header-only (`x-goog-api-key`) auth for Gemini LLM and Google Veo. |
| | `OPENAI_COMPAT_BASE_URL`, `OPENAI_COMPAT_API_KEY` | *(optional)* | OpenAI-compatible or local Ollama (`http://127.0.0.1:11434/v1`) endpoint. |
| **Visual Providers** | `VISUAL_PROVIDER` | *(none — fail-closed)* | **`pexels`** ($0.00 stock video), **`veo`** (Google Veo), **`fal`** (fal.ai Wan 2.1/Kling), or **`local_footage`** ($0.00 local clips). **Production never defaults or falls back to `synthetic`.** |
| | `PEXELS_API_KEY` | *(required for `pexels`)* | Free Pexels Video API key (`Authorization` header, $0.00, 200 req/hr). |
| | `FAL_KEY` | *(required for `fal`)* | fal.ai API key (`Authorization: Key ...`, requires `ALLOW_PAID_INFERENCE=true`). |
| | `VISUAL_MODEL` | provider default | Optional override (`veo-3.0-generate-001` or `fal-ai/wan/v2.1/1.3b/text-to-video`). |
| | `VISUAL_LOCAL_DIR` | *(required for `local_footage`)* | Directory containing `scenes.json` or `scene_00.mp4`..`scene_NN.mp4`. |

---

## 6. Database Schema & Migrations (PostgreSQL 16)

All 15 relational tables enforce composite tenant foreign keys (`(workspace_id, id)`, `(workspace_id, production_run_id, id)`, `(workspace_id, series_id, id)`) and `CHECK` constraints, verified in CI via full `alembic upgrade head -> downgrade base -> upgrade head` and zero ORM drift (`compare_metadata`):

- **`001_initial_core` (9 tables):** `workspaces`, `channels`, `workers`, `production_runs`, `jobs`, `artifacts`, `approval_records`, `model_usage_ledger`, `audit_events` + `trg_production_runs_updated_at`.
- **`002_fiction_story_bible` (6 tables):** `story_series`, `story_characters`, `story_episodes`, `story_facts`, `character_knowledge_states`, `story_timeline_events` + `updated_at` triggers.
- **`003_audit_hardening`:** Adds `approval_records.signing_key_id` & `signature_version` (`v1`/`v2`), `story_episodes.featured_characters_json` & `facts_to_reveal_json`, and `learned_in_episode_num >= 0` for Episode-0 baseline knowledge.

---

## 7. Automated Workflows & CLI Playbook

### A. Setup & Mandatory Quality Gates (Zero Docker / Zero Network)

**Windows 11 PowerShell (existing `.venv`):**
```powershell
git pull origin main
python scripts/verify_host_env.py --allow-no-docker
uv sync --frozen --dev --active

# Mandatory static analysis, strict typing, architecture boundaries, unit & security suites
uv run --active ruff check src tests scripts
uv run --active mypy src
uv run --active pytest tests/unit tests/security -v -rs
```

**Linux / macOS:**
```bash
python3 scripts/verify_host_env.py --allow-no-docker
uv sync --frozen --dev
uv run ruff check src tests scripts
uv run mypy src
uv run pytest tests/unit tests/security -v -rs
```

### B. Live PostgreSQL 16 + S3/Silo + Alembic + FFmpeg Integration Gate

```powershell
# 1. Start localhost-only Postgres 16.4 + Silo S3 server
.\scripts\bootstrap.ps1

# 2. Verify full reversible Alembic migration cycle
uv run --active alembic upgrade head
uv run --active alembic downgrade base
uv run --active alembic upgrade head

# 3. Run all live integration tests (must have 0 skips)
$env:RUN_INTEGRATION_TESTS="1"
$env:TEST_DATABASE_URL="postgresql+psycopg://media_user:change_me_local_dev_only@127.0.0.1:5432/media_platform"
uv run --active pytest tests/integration -v -rs
```

### C. Content & Real-Visual End-to-End Automated Runs

```powershell
# Phase 2: Benchmark structured LLM + FileLLMCache ($0.00 mock or configured provider)
uv run --active python scripts/benchmark_llm.py --profile mock_dev --runs 3

# Phase 3: Run Fiction Engine Story Bible epistemic-leak detection & auto-repair demo
uv run --active python scripts/demo_fiction_episode.py

# Phase 4 (P0 Acceptance): Render the 3-scene real-footage thriller Short + Contact Sheet + JSON Report
# Option 1 ($0.00 real vertical stock video via Pexels):
$env:VISUAL_PROVIDER="pexels"
$env:PEXELS_API_KEY="YOUR_PEXELS_KEY"
uv run --active python scripts/run_real_visual_acceptance.py

# Option 2 (Bespoke AI video via Google Veo or fal.ai — requires explicit paid opt-in):
$env:VISUAL_PROVIDER="veo"           # or "fal"
$env:GEMINI_API_KEY="YOUR_KEY"       # or $env:FAL_KEY="YOUR_KEY"
$env:ALLOW_PAID_INFERENCE="true"
uv run --active python scripts/run_real_visual_acceptance.py

# Option 3 ($0.00 local real footage directory):
uv run --active python scripts/run_real_visual_acceptance.py --visuals local_footage --visual-local-dir ./my_clips
```

Inspect the acceptance outputs before approving:
- `scratch/p0_acceptance/run_<id>/output/visual_contact_sheet.png` (3-frame/scene visual inspection grid)
- `scratch/p0_acceptance/run_<id>/output/final_short.mp4` (final 1080×1920 MP4 with synced narration & `.ass` captions)
- `scratch/p0_acceptance/run_<id>/output/acceptance_report.json` (per-scene prompts, provider IDs, paths, motion & relevance scores, QA report)

### D. Autonomous Single-Laptop Production Worker (`MediaRenderWorker`)

```powershell
# Development single-job execution with explicit local hardware capability promotion & real visuals:
$env:VISUAL_PROVIDER="pexels"
$env:PEXELS_API_KEY="YOUR_PEXELS_KEY"
uv run --active python scripts/run_media_worker.py --once --visuals pexels --trust-local-probe

# Production continuous worker with existing registered credentials, Kokoro ONNX TTS & faster-whisper:
uv run --active python scripts/run_media_worker.py `
  --worker-id "<WORKER_UUID>" `
  --worker-token "<BEARER_TOKEN>" `
  --visuals pexels `
  --tts kokoro --kokoro-model .\.cache\models\kokoro\kokoro-v1.0.onnx --kokoro-voices .\.cache\models\kokoro\voices-v1.0.bin `
  --aligner whisper --whisper-model base.en
```

Optional local neural model verification (outside CI):
```powershell
uv run --active python scripts/smoke_test_local_models.py --piper-model .\.cache\models\piper\en_US-lessac-medium.onnx
```

---

## 8. Hard Security, Budget, Anti-Placeholder & Reliability Guarantees

- **Zero Silent Paid Spend:** `ALLOW_PAID_INFERENCE=false`, `DAILY_BUDGET_USD=0.00`, and `PER_JOB_MAX_COST_USD=0.00` by default. Paid LLM calls use ACID `SELECT ... FROM workspaces FOR UPDATE` reservations; paid visual providers (`veo`, `fal`) raise `BudgetEnforcementError` unless `ALLOW_PAID_INFERENCE=true`.
- **Zero Production Placeholders:** Production CLIs (`run_media_worker.py`, `demo_render_short.py`, `run_real_visual_acceptance.py`) and default `MediaProductionPipeline(allow_placeholder_visuals=False)` reject `SyntheticVisualAdapter`, solid-color frames, flat geometric color bands, static/frozen videos, duplicate scene clips, and off-topic footage before FFmpeg composition.
- **Strict Run Binding & Complete `AssetManifestV2` Lineage:** `MediaRenderWorker` binds every job's `ProductionPackageV1` to its exact PostgreSQL `ProductionRun` and `Channel` (failing closed on payload vs. persisted digest divergence). `AssetManifestV2` independently re-hashes all files on disk, records full `voice_master` and `mixed_audio` provenance, and assigns retry-stable deterministic UUIDv5 artifact IDs.
- **Cooperative Cancellation & Orphan Storage GC:** Operator cancellation or lease loss signals `CancellationToken`, terminates active FFmpeg/ffprobe subprocesses cleanly, rolls back without committing `Artifact` rows, cleans up scratch files in `finally:`, and leaves unreferenced S3 objects for retention-safe `ArtifactGarbageCollector` sweeps (which defer automatically while workspace jobs are active).
- **Cryptographic Approval Lock (Zero Bypass):** Transitioning to `APPROVED` or `PUBLISHED` unconditionally verifies a `v2` HMAC-SHA256 `ApprovalRecord` binding MP4 bytes and Unicode-NFC `PublishBundle`. Rework automatically invalidates prior approvals; `PUBLISHED` requires receipt-gated `record_publication()`.
- **Zero Shell Injection & Path/Secret Hygiene:** `shell=True`, `os.system()`, and FFmpeg `drawtext` are banned (`ruff S602/S605` + AST tests). All paths pass `safe_resolve_path()`, API keys travel exclusively in HTTP headers, and post-traceback log redaction scrubs secrets while preserving `fencing_token` and LLM token counts.

---

## 9. CI/CD Pipeline (`.github/workflows/ci.yml`)

Every PR and push to `main` runs two least-privilege (`permissions: contents: read`) jobs on `ubuntu-latest`:

1. **Lint, Type Check, Unit & Security Tests:** `uv sync --frozen --dev`, `ruff check src tests scripts` (including Bandit `S` & `PTH` rules), `mypy --strict` across `src/`, and `pytest tests/unit tests/security`.
2. **Integration Tests (PostgreSQL 16 + S3/Silo + Alembic + FFmpeg):** Installs `ffmpeg` and `fonts-dejavu-core`, boots `postgres:16.4-alpine` + `pgsty/silo:latest`, verifies Alembic `upgrade head -> downgrade base -> upgrade head`, runs `pytest tests/integration` with JUnit XML **zero-skip enforcement**, and tears down volumes cleanly.

---

## 10. Autonomous Agent & Documentation Index

- **[`CLAUDE.md`](CLAUDE.md)** — Root operating specification and non-negotiable engineering guardrails for coding agents.
- **[`.claude/skills/`](.claude/skills/)** — Modular Claude Code automation skills:
  - [`project-architecture`](.claude/skills/project-architecture/SKILL.md) — Complete 5-plane architecture, DB schema, contracts, and AST boundary rules.
  - [`automated-pipeline-ops`](.claude/skills/automated-pipeline-ops/SKILL.md) — End-to-end local/worker execution, visual providers, acceptance testing, and storage GC runbook.
  - [`quality-and-ci-gate`](.claude/skills/quality-and-ci-gate/SKILL.md) — Mandatory lint, strict mypy, security, Alembic, and zero-skip integration verification workflow.
  - [`phase-implementation-playbook`](.claude/skills/phase-implementation-playbook/SKILL.md) — Autonomous build playbooks for Phase 5 (Approval Console), Phase 6 (Publishers), and Phases 7–13.
- **[`docs/README.md`](docs/README.md)** — Architecture ADRs (`001`–`003`), component matrix, risk register, audit reports (`docs/audit/`), and setup guides (`docs/guides/`).
