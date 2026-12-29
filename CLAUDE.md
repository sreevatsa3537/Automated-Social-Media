# CLAUDE.md — Autonomous Agent Operating Spec & Engineering Guardrails

## 1. System Identity & Current Baseline
Proprietary **Python 3.12 modular monolith** (`src/media_platform/`) for an autonomous AI short-form media production platform (serialized psychological thriller Shorts for YouTube Shorts & Instagram Reels first; later Trend Engine, multi-laptop execution, and multi-tenant SaaS).

- **Completed on `main` (PRs #1–#12):**
  - **Phase 0–1:** Architecture ADRs (`001`–`003`), fail-fast Pydantic config, `safe_resolve_path`, cycle-safe post-traceback log redaction, PostgreSQL 16 schema (`001`–`003`, 15 tables), `PostgresJobQueue` (`FOR UPDATE SKIP LOCKED`, `clock_timestamp()`, fencing tokens, backoff, cancellation), `ApprovalService` (`v2` HMAC-SHA256 + key rotation + reviewer allowlist), create-only S3/Silo & local storage adapters.
  - **Phase 2:** ACID two-phase `BudgetPolicyEnforcer`, `config/model_profiles.yaml`, `StructuredLLMService` (bounded repair + `FileLLMCache`), Gemini/OpenAI-compat/Mock LLM providers.
  - **Phase 3:** `FictionEngine` + relational Story Bible (`story_*` tables) + Stage 1 zero-token `DeterministicContinuityValidator` + optional Stage 2 critic (`MAX_SCRIPT_REVISIONS = 2`) emitting `ProductionPackageV1`.
  - **Milestone M2 & PR #9:** `WorkerRegistryService` (salted `scrypt` tokens, `unquarantine_worker_with_token_rotation()`, `permanently_revoke_worker()`, staged capabilities), `ProductionRunLifecycleService` (mandatory zero-bypass HMAC check, rework invalidation, receipt-gated `record_publication()`), `PlatformContainer` composition root.
  - **Phase 4A, 4B & 4B.1 (PR #12):** `MediaProductionPipeline` (`AssetManifestV2` with full `voice_master`/`mixed_audio` provenance, deterministic UUIDv5 artifact IDs, `ProductionDurationPolicy`, cooperative `CancellationToken`, bitexact two-pass `-14 LUFS` audio mix, sanitized `.ass` subtitles `MarginV >= 420`, `FFmpegRenderer` `h264_qsv -> libx264`, `TechnicalQAGate`), local neural adapters (`PiperTTSAdapter`, `KokoroOnnxTTSAdapter`, transcript-constrained `FasterWhisperAlignmentAdapter`), `MediaRenderWorker` (strict `ProductionRun` binding, memory-bounded `run_forever()`, disk guard, scratch cleanup), and retention-safe `ArtifactGarbageCollector`.
- **Active Branch (`fix/p0-real-visual-production` — PR #13):** Real multi-provider visual footage layer (`VisualProviderSettings`, `build_scene_visual_prompt()`, `PexelsVideoAdapter`, `GeminiVeoVideoAdapter`, `FalVideoAdapter`, `LocalFootageDirectoryAdapter`, fail-closed `build_visual_adapter()`, strict pre-render `VisualAssetValidator`, 3-frame/scene `generate_visual_contact_sheet()`, live video-clip `FFmpegRenderer`, and `scripts/run_real_visual_acceptance.py`).
- **Next Scheduled Milestone:** **Phase 5 — Human Approval Console** (FastAPI + Jinja2 + HTMX in `src/media_platform/web/`), followed by **Phase 6 — Official YouTube/Instagram Publishers & Analytics**.

---

## 2. Progressive Disclosure & `.claude/skills/`

Load the matching project skill before modifying code or running automation:
- **Architecture, schema, contracts & boundaries:** `.claude/skills/project-architecture/SKILL.md`
- **Running pipelines, workers, visual providers, acceptance tests & GC:** `.claude/skills/automated-pipeline-ops/SKILL.md`
- **Mandatory lint, mypy, unit/security, Alembic & live integration gates:** `.claude/skills/quality-and-ci-gate/SKILL.md`
- **Building Phase 5, Phase 6, or Phases 7–13 autonomously:** `.claude/skills/phase-implementation-playbook/SKILL.md`

Detailed specs live in `README.md`, `docs/README.md`, `docs/architecture/`, `docs/audit/`, and `docs/guides/`.

---

## 3. Five-Plane Architectural Boundaries (AST-Enforced)

Every absolute AND relative import is verified automatically by `tests/unit/test_architecture_boundaries.py`. **Never violate these boundaries:**

1. **Control Plane (`src/media_platform/control/`, `web/`):** KIOSK deterministic supervisor (`budget.py`, `job_queue.py`, `approvals.py`, `workers.py`, `runs.py`, `storage_gc.py`). **FORBIDDEN** from importing `adapters/`, `engines/`, `production/`, `runtime/`, or `worker/`. Never run FFmpeg encodes or raw LLM loops in web threads.
2. **Content Plane (`src/media_platform/engines/`, `contracts/`):** `FictionEngine` and future `TrendEngine`. Depends on `ports/` (`StructuredLLMGeneratorPort`) and emits ONLY `ProductionPackageV1`. **FORBIDDEN** from importing `production/`, `adapters/`, `runtime/`, or `worker/`.
3. **Production Plane (`src/media_platform/production/`):** Shared deterministic media factory consuming ONLY `ProductionPackageV1` and emitting MP4s, contact sheets, QA reports, and `AssetManifestV2`. **FORBIDDEN** from importing `engines/`, `adapters/`, `runtime/`, or `worker/`.
4. **Data Plane (`src/media_platform/db/`):** PostgreSQL 16 models (`core.py`, `fiction.py`), pooled sessions (`session.py`), and Alembic migrations (`001`–`003`). **FORBIDDEN** from importing `adapters/`, `control/`, `engines/`, `production/`, `runtime/`, or `worker/`.
5. **External Integration Plane (`src/media_platform/ports/`, `adapters/`):** Typed `Protocol` contracts (`ports/`) and vendor adapters (`adapters/`). `ports/` and `contracts/` NEVER import `adapters/`, `db/`, `control/`, `engines/`, `production/`, `runtime/`, or `worker/`. `adapters/` NEVER imports `control/`, `db/`, `engines/`, `production/`, `runtime/`, or `worker/`.
6. **Edge Topologies:** `runtime/` (composition root) may wire planes together at startup, and lower planes NEVER import `runtime/`. `worker/` hosts execution loops and NEVER imports `web/`.

---

## 4. Non-Negotiable Security, Budget, Visual & Reliability Invariants

1. **Zero Silent Paid Inference:** `ALLOW_PAID_INFERENCE=false`, `DAILY_BUDGET_USD=0.00`, and `PER_JOB_MAX_COST_USD=0.00` by default. Every paid LLM call MUST reserve budget via ACID `SELECT ... FROM workspaces FOR UPDATE` before opening a socket and re-check on every fallback/retry. Paid visual providers (`veo`, `fal`) MUST reject calls when `ALLOW_PAID_INFERENCE=false`.
2. **Zero Placeholder Visuals in Production:** Production CLIs (`scripts/run_media_worker.py`, `scripts/demo_render_short.py`, `scripts/run_real_visual_acceptance.py`) and default `MediaProductionPipeline(allow_placeholder_visuals=False)` MUST NEVER select or silently fall back to `SyntheticVisualAdapter`. Every scene visual MUST pass `VisualAssetValidator` (no placeholders, no solid/geometric frames, real motion for videos, no cross-scene duplicates, semantic keyword alignment) and emit a `visual_contact_sheet.png`.
3. **Strict Package-to-Run Binding & `AssetManifestV2` Provenance:** `MediaRenderWorker._load_package_for_job()` MUST bind `ProductionPackageV1` to the exact `ProductionRun` and `Channel` (`workspace_id`, `channel_id`, `engine_type`, authoritative `run.production_package` digest match). `MediaProductionPipeline` MUST independently hash files on disk before upload and record complete `voice_master` and `mixed_audio` provenance in `AssetManifestV2` with deterministic UUIDv5 artifact IDs.
4. **Coherent Duration Policy & Cooperative Cancellation:** `ProductionDurationPolicy` MUST validate estimated durations at admission/planning (before TTS) and actual durations in `resolve_scene_timings()` (before visuals/mixing/render). Long-running stages and FFmpeg/ffprobe subprocesses MUST check `CancellationToken` (`run_cancellable_subprocess`), abort promptly without committing `Artifact` rows, and clean up scratch directories in `finally:`.
5. **Deadlock-Free PostgreSQL Wall-Clock Queue:** Always acquire locks in global **`Worker -> Job`** order. Use PostgreSQL `clock_timestamp()` (never Python `datetime.now()` for lease expiry), enforce monotonic `fencing_token` inside `*_in_session()` Unit-of-Work transactions, and scope idempotency keys to `(workspace_id, job_type, idempotency_key)` with canonical payload digest verification.
6. **Zero-Bypass Cryptographic Approval Lock:** `ProductionRunLifecycleService` MUST unconditionally verify `v2` HMAC-SHA256 `ApprovalRecord`s via `ApprovalService` before `APPROVED` or `PUBLISHED` (zero bypass flags). Rework transitions MUST atomically invalidate active approvals. `PUBLISHED` MUST go through receipt-gated `record_publication()`. Workers NEVER hold `APPROVAL_SIGNING_KEY` or publishing OAuth tokens.
7. **Zero Shell Injection & Safe Subtitles:** `shell=True`, `os.system()`, and FFmpeg `drawtext` are permanently banned (`ruff S602/S605` + `tests/security/test_production_safety.py`). Invoke `ffmpeg`/`ffprobe`/`piper` exclusively via `list[str]` with `shell=False` and explicit timeouts. Burn captions strictly via sanitized relative `.ass` files with `MarginV >= 420`.
8. **Path, Storage & Secret Hygiene:** Resolve local paths via `safe_resolve_path(base_dir, target)`. Upload immutable artifacts via create-only `IfNoneMatch="*"` / hardlink + `ChecksumSHA256` + `fsync` + atomic `replace()`. Use `SecretStr`, send API keys only in HTTP headers (never query strings), and keep `_redact_secrets` running post-traceback in `core/logging.py`.
9. **Safe Orphan Storage GC:** Never eagerly delete content-addressed objects on job failure (concurrent runs may share objects). Use retention-based `ArtifactGarbageCollector` which defers while workspace jobs are `LEASED`/`RUNNING`.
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

When touching DB models, migrations, storage, worker, queue, or media pipeline, also run:
```powershell
uv run --active alembic upgrade head
uv run --active alembic downgrade base
uv run --active alembic upgrade head
$env:RUN_INTEGRATION_TESTS="1"
uv run --active pytest tests/integration -v -rs
```

- **No Dishonest Reporting:** Never claim CI passed, a live render succeeded, or visual quality is verified unless the command actually ran and succeeded.
- **Non-Destructive Git:** Never force-push `main`, rewrite shared history, or commit `.env`, `.mp4`/`.wav`/`.png` outputs, SQLite files, or model weights.
