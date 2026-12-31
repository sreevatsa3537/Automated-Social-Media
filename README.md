# Automated Social Media — Autonomous AI Media Platform

A proprietary **Python 3.12 modular monolith** (`src/media_platform/`) for autonomously planning, scripting, visually directing, validating, rendering, reviewing, and publishing original serialized short-form vertical films (**YouTube Shorts**, **Instagram Reels**, and **<= 300s vertical films**).

Engineered across **five strict, AST-enforced architectural planes** backed by **PostgreSQL 16**, **S3-compatible object storage (Silo/MinIO/R2)**, and **deterministic FFmpeg rendering**, the platform runs cleanly on a single Windows 11 or Linux laptop today at **`$0.00` default spend** while preserving clean seams for multi-engine content generation, multi-laptop worker fleets, and eventual multi-tenant SaaS.

*Last updated: 2026-12-31 (`main` @ PR #16 merged — Phases 0–4, P0 Real Visuals & Open-Generative-AI, Admin ProviderPolicy, Continuity/Voice Lock + Migration 004, VisualDirector + ShotPlans, Multimodal Gemini Visual QA, Cross-Episode Hydration & References, Verified Checkpointing, and `AutonomousFilmOrchestrator` complete and green in GitHub Actions CI).*

---

## 1. Project Mission & End-to-End Automation Overview

The system transforms a serialized narrative (or future trend brief) into a publish-ready, visually & technically audited, human-approved **1080x1920 (9:16) 30 fps H.264/AAC MP4** without manual video editing:

```text
[1. Orchestration & Content Plane: AutonomousFilmOrchestrator -> FictionEngine -> VisualDirector]
   AutonomousFilmOrchestrator.start_episode_production() (deterministic UUIDv5 idempotency,
   serialized episode sequencing requiring Ep N-1 APPROVED/PUBLISHED, partial-failure recovery)
   -> Relational Story Bible (PostgreSQL 16: series, characters, facts, epistemic knowledge,
      cross-episode recurring prop ledger & historical clue replay via StoryEpisode.script_json)
   -> Stage 1 Zero-Token Continuity Gate (epistemic leaks, introduction/death boundaries,
      payoff-before-setup clue chronology, destroyed-prop & flashback guards, causal links, <=30s/beat)
   -> VisualDirector (sequential <=2 shots/chunk, deterministic validate_shot_plan(), hash-bound
      ShotPlanApproval, bounded semantic repair)
   -> Emits immutable ProductionPackageV2 (locked narrator/character voices, VisualContinuitySpec,
      ShotPlanBatch, <=300s cap; ProductionPackageV1 100% preserved)
        │
        ▼
[2. Control Plane: KIOSK Supervisor (control/)]
   BudgetPolicyEnforcer (ACID FOR UPDATE reservations, ALLOW_PAID_INFERENCE=false default)
   -> ProviderPolicyService (Admin per-channel allowlists; synthetic permanently banned in prod)
   -> ProductionRunLifecycleService (explicit state machine + strict package binding)
   -> PostgresJobQueue (FOR UPDATE SKIP LOCKED, DB clock_timestamp() leases, fencing_token)
   -> WorkerRegistryService (256-bit salted scrypt bearer tokens, declared vs. verified capabilities)
   -> PostgresVisualReferenceResolver (tenant-scoped cross-episode Artifact reference staging)
   -> PostgresProductionCheckpointStore (canonical SHA-256 fingerprint checkpoints on Artifact)
        │
        ▼
[3. Execution Runtime: MediaRenderWorker (worker/)]
   Disk Admission Guard -> Serialized Authenticated Claim -> Background Lease Heartbeat & Cancel
   -> Strict ProductionRun <-> ProductionPackage (V1/V2) Binding + Narrator Provider Consistency
   -> Preflight FILM_DURATION_POLICY Check (<=300s hard cap; destination overrides 60s/90s/300s)
        │
        ▼
[4. Production Plane: MediaProductionPipeline (production/)]
   ScenePlanner (ShotPlan-driven deterministic compile_shot_plan_visual_prompt() + 0ms drift math)
   -> Resumable Artifact Checkpoints (skip completed TTS, alignment, visuals, QA, BGM, mix, render
      across retries and scratch-directory deletion; invalidate on any material upstream change)
   -> TTS (VoiceStudio with live capability preflight & single-pass fallback / Kokoro / Piper)
      + Forced Alignment (transcript-constrained faster-whisper / Proportional)
   -> Padded 48 kHz Voice Master + Mobile-Safe Sanitized .ass Subtitles (MarginV >= 420, zero drawtext)
   -> Compatible Visual Reference Selection (location, env, time, lighting, wardrobe, prop state, SHA-256)
   -> Real Scene-Specific Visuals (sd_cpp / muapi / open_gen_ai / wan2gp / hybrid / veo / fal / pexels / local_footage)
   -> Closed-Loop Multimodal Visual QA (GeminiShotPlanVisualQAReviewer on gemini_free, FFmpeg 20%/50%/80%
      frame sampling, conservative PASS/FAIL/NEEDS_HUMAN_REVIEW/UNVERIFIED, <=2 bounded retries/scene)
   -> Strict VisualAssetValidator + Annotated Contact Sheet PNG (setpts=PTS-STARTPTS)
   -> Two-Pass EBU R128 (-14 LUFS) Sidechain-Ducked Audio Mix (FFmpegAudioMixer)
   -> 9:16 1080x1920 MP4 Render (h264_qsv primary -> libx264 fallback, shell=False, cancellable)
   -> Automated TechnicalQAGate (ffprobe, < 100 ms A/V sync, -14 +/- 1 LUFS, black/silence, <=300s)
   -> Independently Re-Hashed Content-Addressed S3/Local Uploads + AssetManifestV2
   -> Atomic Unit-of-Work Commit (complete_job_in_session + Artifact rows + Run -> AWAITING_APPROVAL)
        │
        ▼
[5. Human Approval Gate: ApprovalService (Phase 5 Web Console Next)]
   Reviewer inspects MP4 + visual_contact_sheet.png + visual_qa_report.json + PublishBundle
   -> v2 HMAC-SHA256 ApprovalRecord (locks approval_id, signing_key_id, MP4 SHA-256, PublishBundle SHA-256)
   -> Never auto-approved or auto-published; any rework invalidates prior approvals automatically
        │
        ▼
[6. Official Publishing & Analytics (Phase 6 Planned)]
   YouTube Data API v3 + Instagram Graph API -> record_publication() requires verified HMAC approval + receipt -> PUBLISHED
```

---

## 2. Implementation Status by Phase (as of 2026-12-31)

| Phase / Milestone | Scope Implemented | Status | PRs & Verification |
| :--- | :--- | :--- | :--- |
| **Phase 0 — Architecture & Host Audit** | ADRs (`001`–`003`), component responsibility matrix, risk register (`R-01`–`R-09`), Mermaid diagrams, `CLAUDE.md`, host & FFmpeg `h264_qsv` audit (`scripts/verify_host_env.py`) | **Complete** | PR #1 · Reconciled & AST-verified |
| **Phase 1 — Core Data, Queue, Approvals & Storage** | `uv` + frozen `uv.lock`, fail-fast Pydantic settings, `safe_resolve_path`, cycle-safe post-traceback secret redactor, 15 PostgreSQL 16 tables with composite `(workspace_id, ...)` FKs & `CHECK` constraints, Alembic `001`–`003`, `PostgresJobQueue` (`FOR UPDATE SKIP LOCKED`, `clock_timestamp()`, `Worker -> Job` lock order, fencing tokens), `ApprovalService` (`v2` HMAC-SHA256 + key rotation + reviewer allowlist), create-only checksummed `S3MinioStorageAdapter` & `LocalObjectStorageAdapter`, `ProductionPackageV1` / `AssetManifestV1` | **Complete (Hardened)** | PRs #1–#3, #7 · Green in CI |
| **Phase 2 — AI Provider Infrastructure & Budgets** | Two-phase ACID `BudgetPolicyEnforcer` (`SELECT ... FROM workspaces FOR UPDATE`, fail-closed `ALLOW_PAID_INFERENCE=false` & `$0.00` defaults), `config/model_profiles.yaml` (`gemini_free` with `fallback_profiles: []`), `StructuredLLMService` (multimodal `LLMMediaInput` + bounded repair + `v2` `FileLLMCache`), `GeminiLLMProvider` (header auth + `inlineData`), `OpenAICompatLLMProvider`, `DeterministicMockLLMProvider` | **Complete (Hardened)** | PRs #4, #7, #16 · Green in CI |
| **Phase 3 — Fiction Engine & Story Bible** | Relational Story Bible models (`story_series`, `story_characters`, `story_episodes`, `story_facts`, `character_knowledge_states`, `story_timeline_events`), `PostgresStoryBibleRepository` & `InMemoryStoryBibleRepository`, two-stage continuity gate (`DeterministicContinuityValidator` + optional `NarrativeContinuityCritic`), `FictionEngine` (`MAX_SCRIPT_REVISIONS=2`) | **Complete (Hardened)** | PRs #5, #7, #15, #16 · Green in CI |
| **Milestone M2 & PR #9 — Control Plane Hardening** | `WorkerRegistryService` (salted `scrypt` tokens, serialized auth, atomic `unquarantine_worker_with_token_rotation()`, `permanently_revoke_worker()`, staged capabilities), `ProductionRunLifecycleService` (mandatory zero-bypass HMAC verification, rework invalidation, receipt-gated `record_publication()`), `PlatformContainer` composition root | **Complete & Audited** | PRs #8, #9 · Green in CI |
| **Phase 4A, 4B & 4B.1 — Media Pipeline, Worker & Provenance** | Local neural adapters (`VoiceStudioTTSAdapter`, `PiperTTSAdapter`, `KokoroOnnxTTSAdapter`, transcript-constrained `FasterWhisperAlignmentAdapter`), `ScenePlanner` + zero-drift `resolve_scene_timings`, `FILM_DURATION_POLICY` (`<=300s`), cooperative `CancellationToken`, sanitized `.ass` subtitles (`MarginV >= 420`), bitexact two-pass `-14 LUFS` `FFmpegAudioMixer`, `FFmpegRenderer` (`h264_qsv` -> `libx264`), `TechnicalQAGate`, **`AssetManifestV2`**, `MediaRenderWorker`, `ArtifactGarbageCollector` | **Complete (Merged)** | PRs #10–#12 · Green in CI |
| **P0 Real Visuals, Open-Generative-AI & Admin Policy** | Multi-provider visual adapters (`sd_cpp`, `muapi`, `open_gen_ai`, `wan2gp`, `hybrid`, `veo`, `fal`, `pexels`, `local_footage`), fail-closed `build_visual_adapter()`, strict `VisualAssetValidator`, annotated contact sheets, `ProviderPolicyService` (`control/provider_policy.py`), `scripts/manage_provider_policy.py`, `scripts/run_real_visual_acceptance.py` | **Complete (Merged)** | PRs #13, #14 · Green in CI |
| **Continuity, Voice Lock & Migration 004** | `ProductionPackageV2` (`NarratorVoiceConfig`, `character_voices`, `VisualContinuitySpec`, `SceneContinuityMetadata`, `<=300s` cap), Alembic Migration `004_continuity_voice_film_cap`, `scripts/run_continuity_acceptance.py` | **Complete (Merged)** | PR #15 · Green in CI |
| **Visual Intelligence, Multimodal QA, Checkpoints & Orchestration** | `ConfigurableTTSProviderPort`, VoiceStudio capability preflight & single-pass fallback, immutable `ShotPlan` / `SpatialRelationship` / `ShotPlanBatch` / `ShotPlanApproval` & pure Python `validate_shot_plan()`, `VisualDirector`, `compile_shot_plan_visual_prompt()`, multimodal `LLMMediaInput` + `GeminiShotPlanVisualQAReviewer` (`gemini_free`, `<=2` bounded regens), cross-episode Story Bible hydration (Postgres/in-memory parity), hardened clue/prop/causal validator, `select_compatible_visual_reference()` + `PostgresVisualReferenceResolver`, `ProductionCheckpointPort` + `PostgresProductionCheckpointStore` (scratch-deletion resumption), `AutonomousFilmOrchestrator` + full E2E acceptance | **Complete (Merged)** | PR #16 (`fe43b31d`) · Green in CI |
| **Phase 5 — Human Approval Console** | FastAPI + Jinja2 + HTMX reviewer web UI (`src/media_platform/web/`): reviewer auth mapped to `AUTHORIZED_REVIEWERS`, CSRF protection, pending `AWAITING_APPROVAL` queue, short-lived presigned MP4, contact-sheet & `visual_qa_report` preview, full `PublishBundle` display, approve/reject wired to `ApprovalService` & `ProductionRunLifecycleService`, audit log viewer | **Next** | Planned (Milestone M4) |
| **Phase 6 — Official Social Publishing & Analytics** | Alembic Migration `005_publishing_and_analytics` (`publication_records`, `analytics_snapshots`, encrypted Control-Plane OAuth store), official YouTube Data API v3 (`videos.insert` resumable upload, `containsSyntheticMedia=True`, 10k/day quota guard) & Instagram Graph API publishers, crash-safe upload reconciliation, analytics poller | **Planned** | Planned (Milestone M5) |
| **Phases 7–13 — Operations, Trend Engine & Scale** | Daily batch scheduler (3–5 Shorts/day), scheduled GC, retention diagnostics -> Trend Engine (`ProductionPackageV1`/`V2`) -> Control Plane HTTP Worker API -> Prometheus/Grafana, `FORCE RLS`, KMS, React portal, and Redis/K8s/Rust only when measured bottlenecks cross ADR-003 gates | **Gate-Controlled** | Per `ADR-003` (Milestone M6) |

---

## 3. Five-Plane Modular Monolith Architecture

All absolute and relative cross-plane imports are **automatically enforced on every commit** by `tests/unit/test_architecture_boundaries.py`:

1. **Control Plane (`src/media_platform/control/`, future `web/`):** KIOSK deterministic supervisor (`budget.py`, `job_queue.py`, `approvals.py`, `workers.py`, `runs.py`, `provider_policy.py`, `storage_gc.py`, `visual_references.py`, `checkpoints.py`). *Forbidden from importing `adapters/`, `engines/`, `production/`, `runtime/`, or `worker/`.*
2. **Content Plane (`src/media_platform/engines/`, `contracts/`):** Pluggable narrative/content engines (`engines/fiction/` — `story_bible.py`, `continuity.py`, `engine.py`, `visual_director.py`, `orchestrator.py`; `engines/trend/` in Phase 9) emitting immutable `ProductionPackageV1` / `ProductionPackageV2` contracts (`contracts/`). *Forbidden from importing `production/`, `adapters/`, `runtime/`, or `worker/`.*
3. **Production Plane (`src/media_platform/production/`):** Shared deterministic media factory (`planner.py`, `visual_prompt.py`, `reference_selector.py`, `checkpoints.py`, `policy.py`, `cancellation.py`, `subtitles.py`, `audio.py`, `visual_validation.py`, `renderer.py`, `qa.py`, `pipeline.py`, `schemas.py`) consuming only `ProductionPackage` and `ports/`. *Forbidden from importing `engines/`, `adapters/`, `db/`, `control/`, `runtime/`, or `worker/`.*
4. **Data Plane (`src/media_platform/db/`):** PostgreSQL 16 relational system of record (SQLite permanently banned per `ADR-002`) with composite tenant FKs, `CHECK` constraints, `updated_at` triggers, hashed-DSN pooled engines (`session.py`), and reversible Alembic migrations (`001`–`004`). *Forbidden from importing `adapters/`, `control/`, `engines/`, `production/`, `runtime/`, or `worker/`.*
5. **External Integration Plane (`src/media_platform/ports/`, `adapters/`):** Typed Python `Protocol` contracts (`ports/llm.py`, `ports/media.py`, `ports/checkpoint.py`, `ports/queue.py`, `ports/storage.py`) and swappable vendor adapters (`adapters/llm/`, `adapters/media/`, `adapters/storage/`). `ports/` and `contracts/` have zero downward imports; `adapters/` never imports `control/`, `db/`, `engines/`, `production/`, `runtime/`, or `worker/`.

**Edge Topologies (Not Extra Architectural Planes):**
- **Composition Root (`src/media_platform/runtime/container.py`):** Assembles settings, DB pools, storage, control services, LLM providers, `VisualDirector`, `GeminiShotPlanVisualQAReviewer`, `PostgresVisualReferenceResolver`, `PostgresProductionCheckpointStore`, `FictionEngine`, and `AutonomousFilmOrchestrator` at startup. Lower planes may never import `runtime/`.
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
│   └── model_profiles.yaml            # Explicit LLM profile registry (gemini_free has fallback_profiles: [])
├── docker/
│   └── docker-compose.infra.yml       # Localhost-only (127.0.0.1) postgres:16.4-alpine + pgsty/silo S3 server
├── docs/
│   ├── README.md                      # Documentation & audit index
│   ├── architecture/                  # ADRs 001–003, component matrix, risk register, Mermaid system diagrams
│   ├── audit/                         # ENGINEERING_AUDIT.md, FINDINGS.md, REMEDIATION_ROADMAP.md, TEST_RESULTS.md
│   ├── ci/github-actions-ci.yml       # Canonical CI workflow template
│   └── guides/
│       ├── local_media_models.md      # VoiceStudio, Piper, Kokoro ONNX, and faster-whisper setup guide
│       └── visual_providers.md        # sd_cpp, muapi, wan2gp, hybrid, pexels, veo, fal, local_footage setup guide
├── scripts/
│   ├── verify_host_env.py             # Non-destructive host hardware & FFmpeg h264_qsv audit
│   ├── bootstrap.ps1 / .sh            # Local .venv & Docker Data Plane bootstrap
│   ├── benchmark_llm.py               # Zero-cost structured LLM + FileLLMCache benchmark CLI
│   ├── demo_fiction_episode.py        # Zero-DB Fiction Engine epistemic leak & auto-repair CLI demo
│   ├── demo_render_short.py           # Zero-DB CLI rendering a 9:16 MP4 with real configured visual footage
│   ├── manage_provider_policy.py      # Admin CLI to inspect/update per-channel ProviderPolicy allowlists
│   ├── run_continuity_acceptance.py   # Continuity, voice-lock, and <=300s film-cap acceptance runner
│   ├── run_real_visual_acceptance.py  # P0 3-scene real-footage acceptance runner
│   ├── run_media_worker.py            # Production MediaRenderWorker daemon CLI (real visuals, VoiceStudio preflight, QA, checkpoints)
│   └── smoke_test_local_models.py     # On-demand local Piper / Kokoro ONNX / faster-whisper smoke test CLI
├── src/media_platform/
│   ├── core/                          # config.py, constants.py (MAX_FILM_DURATION_SEC=300), visual_config.py, logging.py, errors.py
│   ├── contracts/                     # production_package.py (V1/V2), shot_plan.py, shot_validation.py, visual_qa.py, visual_types.py, asset_manifest.py (V1/V2)
│   ├── ports/                         # llm.py (LLMMediaInput), media.py (ConfigurableTTS, VisualReferenceResolver, ShotPlanVisualQA), checkpoint.py, queue.py, storage.py
│   ├── db/
│   │   ├── session.py                 # Hashed-DSN cached SQLAlchemy 2.0 pools & session_scope()
│   │   ├── models/                    # core.py (9 tables) & fiction.py (6 Story Bible tables)
│   │   └── migrations/versions/       # 001_initial_core, 002_fiction_story_bible, 003_audit_hardening, 004_continuity_voice_film_cap
│   ├── control/                       # budget.py, job_queue.py, approvals.py, workers.py, runs.py, provider_policy.py, storage_gc.py, visual_references.py, checkpoints.py
│   ├── adapters/
│   │   ├── llm/                       # gemini_provider.py (inlineData), openai_compat_provider.py, mock_provider.py, cache.py, structured.py
│   │   ├── media/                     # visual_providers.py, gemini_visual_qa.py, voicestudio_tts.py, piper_tts.py, kokoro_tts.py, whisper_aligner.py, synthetic.py (test-only)
│   │   └── storage/                   # s3_minio.py (create-only single/multipart) & local_fs.py (hardlink + signed URLs)
│   ├── engines/fiction/               # story_bible.py, continuity.py, engine.py, visual_director.py, orchestrator.py, schemas.py
│   ├── production/                    # planner.py, visual_prompt.py, reference_selector.py, checkpoints.py, policy.py, cancellation.py, subtitles.py, audio.py, visual_validation.py, renderer.py, qa.py, pipeline.py, schemas.py
│   ├── worker/                        # probe.py (FFmpeg 4–7+ hardware prober) & runtime.py (MediaRenderWorker)
│   └── runtime/                       # container.py (PlatformContainer composition root)
└── tests/
    ├── unit/                          # Boundaries, contracts, config, container, budget, queue, workers, runs, LLM, fiction, VisualDirector, VisualQA, references, checkpoints, orchestrator
    ├── security/                      # Approval HMAC lock, path safety, log redaction, storage immutability, shell/drawtext AST checks
    └── integration/                   # Live PG16 migrations/FKs, concurrency races, Story Bible parity, reference resolver, checkpointing, orchestrator E2E, S3/Silo, FFmpeg worker E2E, orphan GC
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
| **Budget & Safety** | `ALLOW_PAID_INFERENCE` | `false` | **Must** be `true` to invoke paid LLM profiles or paid visual APIs (`muapi`, `open_gen_ai`, `veo`, `fal`). |
| | `DAILY_BUDGET_USD` / `PER_JOB_MAX_COST_USD` | `0.00` / `0.00` | Hard PostgreSQL two-phase reservation ceilings per workspace/job. |
| **Approvals** | `APPROVAL_SIGNING_KEY` | *(required in staging/prod)* | Control-Plane-only HMAC-SHA256 key (`>= 32` chars, high entropy, no edge whitespace). Never provisioned to workers. |
| | `AUTHORIZED_REVIEWERS` | `[]` | Comma-separated or JSON list of allowed reviewer IDs (non-empty required in staging/prod). |
| **LLM & Visual QA** | `GEMINI_API_KEY` | *(optional)* | Header-only (`x-goog-api-key`) auth for `gemini_free` (`VisualDirector`, `GeminiShotPlanVisualQAReviewer`) and Veo. |
| | `OPENAI_COMPAT_BASE_URL`, `OPENAI_COMPAT_API_KEY` | *(optional)* | OpenAI-compatible or local FreeLLMAPI/Ollama endpoint (rejects multimodal image inputs fail-closed). |
| **Visual Providers** | `VISUAL_PROVIDER` | *(none — fail-closed)* | `sd_cpp` ($0.00 local keyframes), `muapi`/`open_gen_ai`, `wan2gp`, `hybrid`, `veo`, `fal`, `pexels` ($0.00 stock), or `local_footage`. **Production never defaults or falls back to `synthetic`.** |
| | `SD_CPP_BIN`, `SD_CPP_MODEL`, `SD_CPP_VAE`, `SD_CPP_LLM` | *(optional)* | Local `stable-diffusion.cpp` (`sd-cli`) Vulkan/CPU/Metal keyframe engine ($0.00). |
| | `PEXELS_API_KEY`, `MUAPI_API_KEY`, `FAL_KEY` | *(optional)* | Provider API keys sent strictly via HTTP headers. |
| **Local Neural TTS** | `VOICESTUDIO_BASE_URL`, `VOICESTUDIO_MODEL`, `VOICESTUDIO_API_KEY` | `http://127.0.0.1:3900`, `omnivoice` | Local VoiceStudio Vulkan/CPU TTS server with live `/health`, `/openapi.json`, `/profiles` preflight. |

---

## 6. Database Schema & Migrations (PostgreSQL 16)

All 15 relational tables enforce composite tenant foreign keys (`(workspace_id, id)`, `(workspace_id, production_run_id, id)`, `(workspace_id, series_id, id)`) and `CHECK` constraints, verified in CI via full `alembic upgrade head -> downgrade base -> upgrade head` and zero ORM drift (`compare_metadata`):

- **`001_initial_core` (9 tables):** `workspaces`, `channels`, `workers`, `production_runs`, `jobs`, `artifacts`, `approval_records`, `model_usage_ledger`, `audit_events` + `trg_production_runs_updated_at`.
- **`002_fiction_story_bible` (6 tables):** `story_series`, `story_characters`, `story_episodes`, `story_facts`, `character_knowledge_states`, `story_timeline_events` + `updated_at` triggers.
- **`003_audit_hardening`:** Adds `approval_records.signing_key_id` & `signature_version` (`v1`/`v2`), `story_episodes.featured_characters_json` & `facts_to_reveal_json`, and `learned_in_episode_num >= 0`.
- **`004_continuity_voice_film_cap`:** Adds persistent narrator lock (`narrator_tts_provider`, `narrator_tts_model`, `narrator_voice_profile_id`, `voice_seed`, `voice_instructions`), `visual_continuity_json`, and `max_film_duration_sec` (`1..300`) on `story_series`; `visual_continuity_override_json` and `target_duration_sec` (`1..300`) on `story_episodes`; and `package_schema_version` (`1.0`/`2.0`) on `production_runs`.

*Note: PR #16 introduced zero new tables or migrations—cross-episode prop/clue state replays from `story_episodes.script_json`, and visual reference metadata and resumable checkpoints reuse `artifacts.provenance_metadata` + content-addressed `ObjectStoragePort`.*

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

# 2. Verify full reversible Alembic migration cycle (001 -> 004 -> base -> 004)
uv run --active alembic upgrade head
uv run --active alembic downgrade base
uv run --active alembic upgrade head

# 3. Run all live integration tests (must have 0 skips)
$env:RUN_INTEGRATION_TESTS="1"
$env:TEST_DATABASE_URL="postgresql+psycopg://media_user:change_me_local_dev_only@127.0.0.1:5432/media_platform"
uv run --active pytest tests/integration -v -rs
```

### C. Autonomous Film Orchestration & Acceptance Runs

```powershell
# Phase 2: Benchmark structured LLM + FileLLMCache
uv run --active python scripts/benchmark_llm.py --profile mock_dev --runs 3

# Phase 3: Run Fiction Engine Story Bible epistemic-leak detection & auto-repair demo
uv run --active python scripts/demo_fiction_episode.py

# P0 Real-Footage Acceptance (supports sd_cpp, pexels, hybrid, veo, fal, local_footage)
$env:VISUAL_PROVIDER="sd_cpp"
uv run --active python scripts/run_real_visual_acceptance.py --tts voicestudio --tts-speed 0.94 --bgm-volume 0.10

# Admin ProviderPolicy governance CLI
uv run --active python scripts/manage_provider_policy.py --help
```

Programmatic entry point for serialized episode production (via `PlatformContainer`):
```python
from media_platform.runtime import PlatformContainer

with PlatformContainer.from_settings() as container:
    assert container.film_orchestrator is not None
    result = container.film_orchestrator.start_episode_production(
        workspace_id=ws_id,
        channel_id=ch_id,
        series_id=series_id,
        episode_number=1,
        profile_name="gemini_free",
        idempotency_key="series:ep1:v1",
        target_duration_sec=60,
    )
    # Enqueues RENDER_SHORT -> MediaRenderWorker renders & halts at AWAITING_APPROVAL
```

### D. Autonomous Single-Laptop Production Worker (`MediaRenderWorker`)

```powershell
# Development single-job execution with real local visuals, VoiceStudio preflight, Visual QA & checkpoints:
$env:VISUAL_PROVIDER="sd_cpp"
uv run --active python scripts/run_media_worker.py --once --visuals sd_cpp --tts voicestudio --trust-local-probe

# Production continuous worker with existing registered credentials & <=300s FILM_DURATION_POLICY:
uv run --active python scripts/run_media_worker.py `
  --worker-id "<WORKER_UUID>" `
  --worker-token "<BEARER_TOKEN>" `
  --visuals sd_cpp `
  --tts voicestudio --tts-speed 0.94 --bgm-volume 0.10 `
  --aligner whisper --whisper-model base.en
```

---

## 8. Hard Security, Budget, Visual QA & Reliability Guarantees

- **Zero Silent Paid Spend:** `ALLOW_PAID_INFERENCE=false`, `DAILY_BUDGET_USD=0.00`, and `PER_JOB_MAX_COST_USD=0.00` by default. `gemini_free` has `fallback_profiles: []` (zero silent paid/local fallback). Paid LLM calls use ACID `SELECT ... FROM workspaces FOR UPDATE` reservations; paid visual providers raise `BudgetEnforcementError` unless both Admin `ProviderPolicy.allow_paid_visuals=True` and `ALLOW_PAID_INFERENCE=true`.
- **Zero Production Placeholders & Honest Visual QA:** Production CLIs and default `MediaProductionPipeline(allow_placeholder_visuals=False)` reject `SyntheticVisualAdapter`, solid frames (per-channel spatial `color_std`), flat geometric bands, static clips, and cross-scene duplicates. `GeminiShotPlanVisualQAReviewer` inspects actual pixels/sampled video frames on `gemini_free` with conservative `PASS`/`FAIL`/`NEEDS_HUMAN_REVIEW`/`UNVERIFIED` verdicts and at most 2 bounded per-scene regenerations.
- **Cross-Episode Continuity & Tenant-Safe References:** `StoryBibleSnapshot` reconstructs episode-N character life state, fact visibility, recurring prop state, and historical clues deterministically from `StoryEpisode.script_json` (exact PostgreSQL/in-memory parity). `PostgresVisualReferenceResolver` enforces workspace ownership, series/episode bounds, path-traversal rejection, and live SHA-256 verification before `select_compatible_visual_reference()` conditions generation.
- **Verified Resumable Checkpoints:** `ProductionCheckpointPort` hashes all material upstream inputs per stage (never bare filenames/scene indices), persists only verified objects in `ObjectStoragePort` + `Artifact`, never caches `FAIL`/`UNVERIFIED` visuals as accepted passes, and resumes cleanly after scratch-directory deletion.
- **Cryptographic Approval Lock (Zero Bypass):** `AutonomousFilmOrchestrator` blocks Episode `N+1` until Episode `N` reaches `APPROVED` or `PUBLISHED` and halts every run at `AWAITING_APPROVAL`. Transitioning to `APPROVED` or `PUBLISHED` unconditionally verifies a `v2` HMAC-SHA256 `ApprovalRecord` via `ApprovalService`.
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
  - [`project-architecture`](.claude/skills/project-architecture/SKILL.md) — Complete 5-plane architecture, DB schema (`001`–`004`), V1/V2/ShotPlan/VisualQA contracts, and AST boundary rules.
  - [`automated-pipeline-ops`](.claude/skills/automated-pipeline-ops/SKILL.md) — End-to-end local/worker execution, visual & VoiceStudio providers, orchestration, checkpoints, and storage GC runbook.
  - [`quality-and-ci-gate`](.claude/skills/quality-and-ci-gate/SKILL.md) — Mandatory lint, strict mypy, security, Alembic, and zero-skip integration verification workflow.
  - [`phase-implementation-playbook`](.claude/skills/phase-implementation-playbook/SKILL.md) — Autonomous build playbooks for Phase 5 (Approval Console), Phase 6 (Publishers), and Phases 7–13.
- **[`docs/README.md`](docs/README.md)** — Architecture ADRs (`001`–`003`), component matrix, risk register, audit reports (`docs/audit/`), and setup guides (`docs/guides/`).
