# CLAUDE.md — Autonomous Agent Operating Spec & Engineering Guardrails

## 1. System Identity & Current Baseline
Proprietary **Python 3.12 modular monolith** (`src/media_platform/`) for an autonomous AI short-form media production platform (serialized psychological thriller Shorts and <= 300s vertical films for YouTube Shorts & Instagram Reels first; later Trend Engine, multi-laptop execution, and multi-tenant SaaS).

- **Completed on `main` (PRs #1–#16, merged through `fe43b31d`):**
  - **Phase 0–1 (PRs #1–#3, #7):** Architecture ADRs (`001`–`003`), fail-fast Pydantic config, `safe_resolve_path`, cycle-safe post-traceback log redaction, PostgreSQL 16 schema (`001`–`003`, 15 tables), `PostgresJobQueue` (`FOR UPDATE SKIP LOCKED`, `clock_timestamp()`, fencing tokens, backoff, cancellation), `ApprovalService` (`v2` HMAC-SHA256 + key rotation + reviewer allowlist), create-only S3/Silo & local storage adapters.
  - **Phase 2 (PRs #4, #7):** ACID two-phase `BudgetPolicyEnforcer`, `config/model_profiles.yaml`, `StructuredLLMService` (bounded repair + `FileLLMCache`), Gemini/OpenAI-compat/Mock LLM providers.
  - **Phase 3 (PRs #5, #7):** `FictionEngine` + relational Story Bible (`story_*` tables) + Stage 1 zero-token `DeterministicContinuityValidator` + optional Stage 2 critic (`MAX_SCRIPT_REVISIONS = 2`).
  - **Milestone M2 & PR #9:** `WorkerRegistryService` (salted `scrypt` tokens, `unquarantine_worker_with_token_rotation()`, `permanently_revoke_worker()`, staged capabilities), `ProductionRunLifecycleService` (mandatory zero-bypass HMAC check, rework invalidation, receipt-gated `record_publication()`), `PlatformContainer` composition root.
  - **Phase 4A, 4B & 4B.1 (PRs #10–#12):** `MediaProductionPipeline` (`AssetManifestV2` with full `voice_master`/`mixed_audio` provenance, deterministic UUIDv5 artifact IDs, `ProductionDurationPolicy`, cooperative `CancellationToken`, bitexact two-pass `-14 LUFS` audio mix, sanitized `.ass` subtitles `MarginV >= 420`, `FFmpegRenderer` `h264_qsv -> libx264`, `TechnicalQAGate`), local neural adapters (`PiperTTSAdapter`, `KokoroOnnxTTSAdapter`, transcript-constrained `FasterWhisperAlignmentAdapter`), `MediaRenderWorker`, and retention-safe `ArtifactGarbageCollector`.
  - **Real Visuals, Open-Generative-AI & Admin Governance (PRs #13–#14):** `VisualProviderSettings`, `build_scene_visual_prompt()`, multi-provider visual adapters (`sd_cpp`, `muapi`, `open_gen_ai`, `wan2gp`, `hybrid`, `veo`, `fal`, `pexels`, `local_footage`), `VoiceStudioTTSAdapter`, fail-closed `build_visual_adapter()`, strict `VisualAssetValidator`, annotated contact sheets, `ProviderPolicyService`, and `scripts/manage_provider_policy.py`.
  - **Continuity, Voice Lock & Migration 004 (PR #15):** `ProductionPackageV2` (`NarratorVoiceConfig`, `character_voices`, `VisualContinuitySpec`, `SceneContinuityMetadata`, `<= 300s` cap), `FILM_DURATION_POLICY`, Alembic Migration `004_continuity_voice_film_cap`, and `scripts/run_continuity_acceptance.py`.
  - **Visual Intelligence & Production Reliability (PR #16):**
    - `ConfigurableTTSProviderPort`, VoiceStudio live capability preflight & single-pass fallback, worker narrator-provider consistency guard, per-beat `<= 30s` check, contact-sheet `setpts=PTS-STARTPTS`, honest `relevance_evidence_source`, per-channel spatial `color_std`.
    - Immutable `ShotPlan`, `SpatialRelationship`, `ShotPlanBatch`, `SceneContractReport`, `ShotPlanApproval`, pure Python `validate_shot_plan()`, `VisualDirector` (chunked `<= 2` shots/request, 1 bounded semantic repair), `ProductionPackageV2.shot_plan_batch`, deterministic `compile_shot_plan_visual_prompt()`, `gemini_free` (`fallback_profiles: []`).
    - Multimodal `LLMMediaInput` + Gemini `inlineData` (`OpenAICompatLLMProvider` fails closed on media), `GeminiShotPlanVisualQAReviewer` (`gemini_free` only, FFmpeg 20%/50%/80% frame sampling, `PASS`/`FAIL`/`NEEDS_HUMAN_REVIEW`/`UNVERIFIED`), and closed-loop bounded per-scene regeneration (`<= 2` retries).
    - Cross-episode historical Story Bible hydration via `StoryEpisode.script_json` replay (`replay_historical_episode_scripts()`, Postgres/in-memory parity), hardened `DeterministicContinuityValidator` (payoff-before-setup clue chronology, destroyed-prop & flashback guards, causal placeholders), `select_compatible_visual_reference()`, and tenant-scoped `PostgresVisualReferenceResolver`.
    - `ProductionCheckpointPort`, canonical SHA-256 stage fingerprints, `PostgresProductionCheckpointStore` / `InMemoryProductionCheckpointStore` (scratch-deletion resumption), and `AutonomousFilmOrchestrator` (deterministic UUIDv5 idempotency, conflict rejection, partial-failure recovery, strict serialized episode sequencing, mandatory `AWAITING_APPROVAL` gate).
- **Next Scheduled Milestone:** **Phase 5 — Human Approval Console** (FastAPI + Jinja2 + HTMX in `src/media_platform/web/`), followed by **Phase 6 — Official YouTube/Instagram Publishers & Analytics** (Migration `005_publishing_and_analytics`).

---

## 2. Progressive Disclosure & `.claude/skills/`

Load the matching project skill before modifying code or running automation:
- **Architecture, schema, contracts & boundaries:** `.claude/skills/project-architecture/SKILL.md`
- **Running pipelines, orchestrator, workers, visual/TTS providers, checkpoints & GC:** `.claude/skills/automated-pipeline-ops/SKILL.md`
- **Mandatory lint, mypy, unit/security, Alembic & live integration gates:** `.claude/skills/quality-and-ci-gate/SKILL.md`
- **Building Phase 5, Phase 6, or Phases 7–13 autonomously:** `.claude/skills/phase-implementation-playbook/SKILL.md`

Detailed specs live in `README.md`, `docs/README.md`, `docs/architecture/`, `docs/audit/`, and `docs/guides/`.

---

## 3. Five-Plane Architectural Boundaries (AST-Enforced)

Every absolute AND relative import is verified automatically by `tests/unit/test_architecture_boundaries.py`. **Never violate these boundaries:**

1. **Control Plane (`src/media_platform/control/`, `web/`):** KIOSK deterministic supervisor (`budget.py`, `job_queue.py`, `approvals.py`, `workers.py`, `runs.py`, `provider_policy.py`, `storage_gc.py`, `visual_references.py`, `checkpoints.py`). **FORBIDDEN** from importing `adapters/`, `engines/`, `production/`, `runtime/`, or `worker/`. Never run FFmpeg encodes or raw LLM loops in web threads.
2. **Content Plane (`src/media_platform/engines/`, `contracts/`):** `FictionEngine`, `VisualDirector`, `AutonomousFilmOrchestrator`, and future `TrendEngine`. Depends on `ports/`, `contracts/`, `control/` (orchestrator only via lifecycle/queue services), and `db/`. Emits ONLY versioned `ProductionPackageV1` / `ProductionPackageV2`. **FORBIDDEN** from importing `production/`, `adapters/`, `runtime/`, or `worker/`.
3. **Production Plane (`src/media_platform/production/`):** Shared deterministic media factory consuming ONLY `ProductionPackage` and `ports/` (`TTSProviderPort`, `VisualGeneratorPort`, `VisualReferenceResolverPort`, `ShotPlanVisualQAReviewerPort`, `ProductionCheckpointPort`, `ObjectStoragePort`). Emits MP4s, contact sheets, QA reports, and `AssetManifestV2`. **FORBIDDEN** from importing `engines/`, `adapters/`, `db/`, `control/`, `runtime/`, or `worker/`.
4. **Data Plane (`src/media_platform/db/`):** PostgreSQL 16 models (`core.py`, `fiction.py`), pooled sessions (`session.py`), and Alembic migrations (`001`–`004`). **FORBIDDEN** from importing `adapters/`, `control/`, `engines/`, `production/`, `runtime/`, or `worker/`.
5. **External Integration Plane (`src/media_platform/ports/`, `adapters/`):** Typed `Protocol` contracts (`ports/`) and vendor adapters (`adapters/`). `ports/` and `contracts/` NEVER import `adapters/`, `db/`, `control/`, `engines/`, `production/`, `runtime/`, or `worker/`. `adapters/` NEVER imports `control/`, `db/`, `engines/`, `production/`, `runtime/`, or `worker/`.
6. **Edge Topologies:** `runtime/` (composition root) wires planes together at startup, and lower planes NEVER import `runtime/`. `worker/` hosts execution loops and NEVER imports `web/`.

---

## 4. Non-Negotiable Security, Budget, Visual & Reliability Invariants

1. **Zero Silent Paid Inference:** `ALLOW_PAID_INFERENCE=false`, `DAILY_BUDGET_USD=0.00`, and `PER_JOB_MAX_COST_USD=0.00` by default. `gemini_free` MUST remain `is_paid_tier=false` with `fallback_profiles=[]`. Paid LLM calls MUST reserve budget via ACID `SELECT ... FROM workspaces FOR UPDATE` before opening a socket. Paid visual providers (`muapi`, `open_gen_ai`, `veo`, `fal`) require BOTH Admin `ProviderPolicy.allow_paid_visuals=True` and `ALLOW_PAID_INFERENCE=true`.
2. **Zero Placeholder Visuals & Honest Multimodal QA:** Production CLIs and default `MediaProductionPipeline(allow_placeholder_visuals=False)` MUST NEVER select or silently fall back to `SyntheticVisualAdapter`. Every scene visual MUST pass `VisualAssetValidator`, emit a `visual_contact_sheet.png`, and (when `ShotPlanBatch` + `GeminiShotPlanVisualQAReviewer` are active) undergo closed-loop bounded regeneration (`<= 2` retries/scene) without fabricating `PASS` on quota exhaustion (`UNVERIFIED`) or ambiguous geometry (`NEEDS_HUMAN_REVIEW`).
3. **Strict Package-to-Run Binding, Checkpoints & `AssetManifestV2`:** `MediaRenderWorker._load_package_for_job()` MUST bind `ProductionPackage` (V1/V2) to the exact `ProductionRun`, `Channel`, and narrator TTS provider. Checkpoints MUST use canonical SHA-256 input fingerprints (never bare filenames/scene indices), verify bytes on download, and NEVER cache `FAIL`/`UNVERIFIED` visuals as accepted passes.
4. **Cross-Episode Continuity & Tenant-Safe References:** Episode `N` Story Bible snapshots MUST project characters, facts, knowledge, recurring props, and clues strictly to `up_to_episode = N - 1` (preserving PostgreSQL/in-memory parity and V1 compatibility). `PostgresVisualReferenceResolver` MUST reject arbitrary paths, unknown UUIDs, cross-workspace artifacts, future episodes, and hash mismatches.
5. **Orchestrator Idempotency & Episode Sequencing:** `AutonomousFilmOrchestrator` MUST derive deterministic `(workspace_id, idempotency_key)` UUIDv5 run IDs, reject conflicting inputs, recover partial failures between Story Bible commit / package persistence / job enqueueing, block Episode `N+1` until Episode `N` reaches `APPROVED` or `PUBLISHED`, and NEVER invoke FFmpeg/adapters directly or auto-approve/auto-publish.
6. **Coherent Duration Policy & Cooperative Cancellation:** `FILM_DURATION_POLICY` enforces the hard `<= 300s` ceiling (with destination overrides `youtube_shorts: 60s`, `instagram_reels: 90s`, `film: 300s`) at preflight and post-TTS. Long-running stages and FFmpeg/ffprobe subprocesses MUST check `CancellationToken` (`run_cancellable_subprocess`).
7. **Deadlock-Free PostgreSQL Wall-Clock Queue:** Always acquire locks in global **`Worker -> Job`** order. Use PostgreSQL `clock_timestamp()`, enforce monotonic `fencing_token` inside `*_in_session()` Unit-of-Work transactions, and scope idempotency keys to `(workspace_id, job_type, idempotency_key)`.
8. **Zero-Bypass Cryptographic Approval Lock:** `ProductionRunLifecycleService` MUST unconditionally verify `v2` HMAC-SHA256 `ApprovalRecord`s via `ApprovalService` before `APPROVED` or `PUBLISHED` (zero bypass flags). Rework transitions MUST atomically invalidate active approvals. `PUBLISHED` MUST go through receipt-gated `record_publication()`. Workers NEVER hold `APPROVAL_SIGNING_KEY` or publishing OAuth tokens.
9. **Zero Shell Injection, Safe Subtitles & Storage/Secret Hygiene:** `shell=True`, `os.system()`, and FFmpeg `drawtext` are permanently banned (`ruff S602/S605` + `tests/security/test_production_safety.py`). Burn captions strictly via sanitized relative `.ass` files (`MarginV >= 420`). Resolve local paths via `safe_resolve_path()`. Upload immutable artifacts via create-only `IfNoneMatch="*"` / hardlink + `ChecksumSHA256` + `fsync` + atomic `replace()`. Use `SecretStr`, HTTP header auth, and post-traceback secret redaction.
10. **Localhost Infra & Production Fail-Closed:** Docker Compose ports (`postgres:16.4-alpine`, `pgsty/silo:latest`) bind exclusively to `127.0.0.1`. Staging/production reject placeholder secrets, `STORAGE_BACKEND=local`, empty `AUTHORIZED_REVIEWERS`, mock LLM providers, and `--trust-local-probe`.

---

## 5. Permanently Banned vs. Gate-Deferred Technologies

- **Permanently Banned:** `SQLite` (ADR-002), `n8n` (split-brain), `MoviePy`, `Blender`, offline `IndexedDB/Service Worker` PWA.
- **Deferred Until Measured Phase Gates (ADR-003):** `Redis`/`Dramatiq` (Phase 10), `Rust` KIOSK / `Prometheus` / `Grafana` / `LangGraph` (Phase 11), `React`/`TypeScript` SPA (Phase 12 — use **FastAPI + Jinja2 + HTMX** in Phase 5), `Kubernetes` (Phase 13).

---

## 6. Mandatory Autonomous Verification Workflow

**Host Baseline:** Windows 11 · Intel Core Ultra 9 285H · Intel Arc `h264_qsv` · 32 GB RAM · Python 3.12 via `uv` (`--active` when `.venv` is active).

Never declare a task complete, merge-ready, or verified without running all applicable gates:

```powershell
# Always required on every change (zero DB/Docker)
uv run --active ruff check src tests scripts
uv run --active mypy src
uv run --active pytest tests/unit tests/security -v -rs
```

When touching DB models, migrations, storage, worker, queue, orchestrator, checkpoints, or media pipeline, also run:
```powershell
uv run --active alembic upgrade head
uv run --active alembic downgrade base
uv run --active alembic upgrade head
$env:RUN_INTEGRATION_TESTS="1"
uv run --active pytest tests/integration -v -rs
```

- **No Dishonest Reporting:** Never claim CI passed, a live render succeeded, or visual quality is verified unless the command actually ran and succeeded on the exact current HEAD.
- **Non-Destructive Git:** Never force-push `main`, rewrite shared history, or commit `.env`, `.mp4`/`.wav`/`.png` outputs, SQLite files, or model weights.
