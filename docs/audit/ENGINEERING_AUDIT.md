# Adversarial Engineering Audit — Automated-Social-Media

- **Repository:** `sreevatsa3537/Automated-Social-Media`
- **Audited Baseline (`main`):** `418474458aea99f6f0e08bd0d81904d8ae36376f`
- **Remediation Branch / PR:** `audit/adversarial-remediation-2026-12` (PR #7)
- **Audit Date:** 2026-12-17

---

## 1. Executive Assessment

The repository establishes a disciplined **five-plane Python 3.12 modular monolith** (`src/media_platform/`) backed by PostgreSQL 16 (no SQLite), AST-enforced import boundaries, strict `mypy` typing, and fail-safe zero-spend defaults (`ALLOW_PAID_INFERENCE=false`, `DAILY_BUDGET_USD=0.00`).

However, adversarial code-level inspection of `main` (`4184744`) uncovered **four verified P0 concurrency/security/accounting defects**, **eight verified P1 data-integrity, caching, storage, and CI defects**, and a stark gap between infrastructure scaffolding and actual end-to-end product capability:

1. **Guaranteed self-deadlock & AB-BA lock inversion in `PostgresJobQueue` (`AUD-04`, `AUD-05`):** Calling `complete_job()` on an operator-cancelled job without an intervening heartbeat opened a second DB connection requesting `FOR UPDATE` on the exact `jobs` row already locked by the outer transaction, causing a deterministic 5-second `lock_timeout` crash (`LockNotAvailable`). `complete_job_in_session` also inverted the global `Worker -> Job` lock order, and `claim_next_job_in_session` upgraded `Worker` from `FOR SHARE` to `UPDATE`. **Resolved in `ec9e855`.**
2. **Non-idempotent budget settlement & terminal-status downgrade (`AUD-01`, `AUD-02`):** `BudgetPolicyEnforcer.settle_success` did not verify `status == 'RESERVED'`, allowing duplicate settlements to double-add `ProductionRun.total_cost_usd` and allowing `settle_zero_cost_failure` to overwrite an already-`SETTLED` row back to `$0.00`. Settlement queries also omitted `workspace_id`/`production_run_id` filters, `settle_timeout_unreconciled` did not reconcile `ProductionRun.total_cost_usd`, and crashed workers left orphaned `RESERVED` rows permanently locked. **Resolved in `fab7732`.**
3. **Approval HMAC replay, timestamp truncation & zero key rotation (`AUD-07`):** `_canonical_signature_input` omitted `approval_id`, truncated `signed_at` to whole seconds, had no `signature_version` or `signing_key_id` for key rotation, accepted low-entropy keys (`"a"*32`), did not validate `video_sha256` hex format, and `record_decision_in_session` did not verify `ProductionRun.channel_id` or `Artifact.sha256_hash` before signing. **Resolved in `d3652ad` + Migration `003_audit_hardening`.**
4. **Story Bible Episode-0 baseline bug & Postgres outline loss (`AUD-11`):** `learned_in_episode_num >= 1` caused `load_snapshot(up_to_episode=0)` to hide all pre-series `initial_knowledge` entering Episode 1; `PostgresStoryBibleRepository` did not persist `featured_characters` or `facts_to_reveal`; re-committing an episode's timeline crashed on the unique constraint. **Resolved in `d3652ad` & `8316b55`.**
5. **Product Completeness Reality:** Phases 0–3 provide a hardened control/data/AI/story foundation (~38% of MVP), while **Phases 4–6 (TTS, Whisper alignment, `.ass` subtitles, FFmpeg render, `ffprobe` QA, FastAPI/HTMX approval UI, worker daemon, YouTube/Instagram official publishers, and analytics) are 0% implemented**.

---

## 2. Subsystem Ratings (Before vs. After Remediation)

*Scores strictly reflect implemented, verified behavior — zero points awarded for planned phases.*

| # | Subsystem | Before (`4184744`) | After (PR #7) | Key Evidence & Remaining Gaps |
| :--- | :--- | :---: | :---: | :--- |
| 1 | System Architecture | 7.5 | **8.0** | Sound 5-plane monolith (`ADR-001`–`003`); still lacks composition root/DI container and runtime `ProductionRun` state-machine orchestrator. |
| 2 | Module Boundaries | 8.5 | **8.5** | Automated AST enforcement for absolute & relative imports; `engines/` still imports `db.models.fiction` enums directly. |
| 3 | Python Code Quality | 7.5 | **8.0** | Dead `resolved.is_symlink()` removed; `tenacity` unused dep & unused `JobStatus.FAILED_RETRYABLE` remain tracked as P3 debt. |
| 4 | Type Safety | 8.5 | **8.5** | `mypy --strict` + `pydantic.mypy` clean across `src/`; `tests/` and `migrations/` remain outside mypy scope. |
| 5 | Database Schema | 8.0 | **9.0** | Migration `003_audit_hardening` adds `signing_key_id`, `signature_version`, `story_episodes` outline columns, and `learned_in_episode_num >= 0`. Missing Phase 6 `publication_records` / `analytics_snapshots`. |
| 6 | Database Migrations | 8.0 | **8.5** | `001 -> 002 -> 003 -> base -> 003` reversible & zero-drift checked via `compare_metadata`; populated-row downgrade tests still needed. |
| 7 | Transaction Management | 6.0 | **8.0** | Eliminated nested-session self-deadlock and AB-BA lock inversion; added `pool_recycle=1800`, `pool_timeout=15`, hashed DSN cache keys. Explicit isolation-level docs still recommended. |
| 8 | Job Queue | 5.5 | **8.5** | Fixed cancel+complete self-deadlock, `Worker -> Job` lock order, `clock_timestamp()` consistency, `TaskQueuePort` signature parity; regression tested against live Postgres 16. |
| 9 | Worker Registration & Lifecycle | 2.5 | **2.5** | Deferred (Phase 4/5): `workers` table + queue status gates exist, but zero `WorkerRegistryService`, token auth, or worker daemon exists yet. |
| 10 | Concurrency & Race Safety | 5.5 | **8.5** | Verified concurrent enqueue, claim, budget reservation, cancel+complete race, and concurrent approval serialization against live PostgreSQL 16. |
| 11 | Idempotency | 6.5 | **8.5** | Job enqueue payload-collision guard, idempotent `complete_job`, idempotent budget settlement state machine, and idempotent episode timeline commits verified. Publisher idempotency deferred to Phase 6. |
| 12 | Budget Enforcement | 5.5 | **8.5** | Fixed double-settlement, terminal-status downgrade, cross-workspace settlement, timeout run-cost reconciliation, fallback cost accounting, and added `reconcile_stale_reservations()`. |
| 13 | LLM Provider Integrations | 6.5 | **8.0** | Added 2 MiB response size cap, HTTP 200 malformed JSON mapping to `TransientProviderError`, and `content: None` fix; still needs live contract tests with real keys and shared HTTP connection pooling. |
| 14 | Structured Generation | 7.0 | **8.5** | `JSONDecoder.raw_decode` fixes trailing-brace prose; cumulative cost/token telemetry preserved across fallback chains. |
| 15 | Cache Correctness | 5.0 | **8.0** | Versioned key (`v2` + `profile_name`), prevented fallback outputs from poisoning primary cache, added `fsync` + POSIX dir `fsync`. Still lacks TTL/size eviction. |
| 16 | Storage Reliability | 6.5 | **8.0** | Added full S3 multipart + abort unit coverage, intra-root symlink chain blocking, POSIX parent-dir `fsync`, and local signed URL verifier. Live S3 multipart integration test still recommended. |
| 17 | Artifact Integrity | 7.5 | **8.5** | `ApprovalService.record_decision_in_session` now verifies `Artifact.sha256_hash` and `ProductionRun.channel_id` before signing. |
| 18 | Cryptographic Approval Security | 5.0 | **9.0** | `v2` HMAC binds `approval_id`, `signing_key_id`, microsecond UTC `signed_at`; key rotation (`verification_keys`) & entropy floor (`>= 8` unique chars) verified in unit + Postgres tests. |
| 19 | Authentication & Authorization | 2.0 | **2.0** | Deferred (Phase 5): static reviewer allowlist exists; HTTP auth, sessions, CSRF, and worker token auth are unbuilt. |
| 20 | Multi-Workspace Isolation | 7.0 | **8.0** | Composite FKs across all 15 tables + explicit `workspace_id` enforcement on budget settlements & Story Bible queries; `FORCE RLS` deferred to Phase 12. |
| 21 | Logging & Secret Redaction | 7.5 | **8.5** | Added cycle guard (`<circular-reference>`), `set`/`frozenset` handling, and `x-goog-api-key`/`x-api-key` redaction; operational structured log emission inside services still sparse. |
| 22 | Testing Quality | 6.0 | **8.5** | Added `test_fiction_engine.py`, `test_fiction_story_bible_pg.py`, `test_approvals_pg.py`, S3 multipart/abort tests, and P0/P1 regression tests across unit, security, and live Postgres suites. |
| 23 | CI/CD | 6.5 | **7.5** | Hardened `docs/ci/github-actions-ci.yml` (frozen `uv.lock` required, `permissions: contents: read`, zero-skip integration check). Requires local Git CLI (`workflow` scope) sync to `.github/workflows/ci.yml`. |
| 24 | Docker Infrastructure | 6.5 | **7.5** | Localhost-only `127.0.0.1` binds, `postgres:16.4-alpine` pinned, `pgsty/silo` healthcheck updated (`mcli`). `pgsty/silo:latest` remains tag-overridable via `MINIO_IMAGE` until a verified digest is pinned. |
| 25 | Deployment Readiness | 2.5 | **2.5** | Deferred (Phase 5–7): no app/worker Dockerfile, health endpoints, graceful drain signal handler, or backup runbook yet. |
| 26 | Observability | 2.0 | **2.0** | Deferred (Phase 7/11): `structlog` configured, but domain services emit minimal telemetry and zero Prometheus metrics exist. |
| 27 | Documentation | 7.0 | **8.5** | Added full `docs/audit/` register, roadmap, and reproducible test results; aligned claims with actual implemented scope. |
| 28 | Developer Experience | 7.0 | **7.5** | Reproducible `uv.lock`, zero-DB CLI demos, and verified local Windows + CI Linux parity; local Windows Docker/WSL2 remains an external host-OS blocker. |
| 29 | Media Production Readiness | 1.0 | **1.0** | Phase 4 not yet started (contracts + host FFmpeg QSV audit only). |
| 30 | Social Media Publishing Readiness | 0.5 | **0.5** | Phase 6 not yet started (pre-publish cryptographic approval gate only). |
| 31 | Overall Product Completeness | 3.5 | **4.0** | Rock-solid hardened foundation for Phases 0–3; end-to-end video production, approval UI, and publishing remain to be built in Phases 4–6. |

---

## 3. Critical Systems Audit Summary

### A. PostgreSQL 16 & Data Architecture
- **Strengths:** Strict PostgreSQL 16 mandate (`DatabaseSettings` rejects SQLite); composite `(workspace_id, id)`, `(workspace_id, production_run_id, id)`, and `(workspace_id, series_id, id)` foreign keys across all 15 tables prevent cross-tenant relational corruption at the DB engine level.
- **Note on `fk_usage_ledger_run_ws` (`ON DELETE RESTRICT`):** Intentional financial-audit safety — deleting a `workspace` or `production_run` that has `model_usage_ledger` rows is blocked at the database layer so spend history cannot be silently erased.
- **Pre-RLS Tenant Discipline:** Until Phase 12 enables `FORCE ROW LEVEL SECURITY` with a non-owner role, every service query must explicitly include `workspace_id` in its `WHERE` clause (remediated in `control/budget.py` settlement paths).

### B. Distributed Job Queue (`control/job_queue.py`)
- **Canonical Lock Ordering:** Enforced globally as **`Worker` (FOR UPDATE when updating heartbeat, FOR SHARE otherwise) -> `Job` (FOR UPDATE / SKIP LOCKED)**, eliminating AB-BA deadlocks and lock-upgrade races.
- **Cancellation + Completion Race:** `complete_job_in_session` never opens a nested connection while holding the `Job` row lock; on operator cancellation it raises `SecurityViolationError(context={"cancelled": True})`, allowing the caller's `session_scope` to roll back staged artifacts and release locks cleanly before `complete_job` durably transitions the job to `CANCELLED`.
- **Remaining Debt:** `JobStatus.FAILED_RETRYABLE` is declared in the enum/constraint but unused (retryable failures transition directly back to `PENDING` with future `available_at`).

### C. Budget Enforcement & LLM Infrastructure
- **Two-Phase State Machine:** `RESERVED` is the only mutable state; transitions to `SETTLED`, `FAILED_ZERO_COST`, and `TIMEOUT_UNRECONCILED` are idempotent on identical repeat calls and fail closed (`BudgetEnforcementError`) on conflicting transitions.
- **Orphaned Holds:** `reconcile_stale_reservations(max_age_seconds=600)` locks abandoned `RESERVED` rows as `TIMEOUT_UNRECONCILED` and charges `ProductionRun.total_cost_usd` conservatively.
- **Cache Integrity:** Cache keys now include `cache_version="v2"` and `profile_name`; fallback outputs never overwrite the primary profile's cache entry; file writes `fsync` both file data and POSIX parent directories.

### D. Cryptographic Approval System (`control/approvals.py`)
- **Versioned `v2` Payload:** HMAC-SHA256 binds `signature_version="v2"`, `signing_key_id`, unique `approval_id`, microsecond-precision UTC `signed_at`, `workspace_id`, `production_run_id`, `video_artifact_id`, `approved_video_sha256`, `approved_bundle_sha256`, `decision`, and `reviewer_id`.
- **Key Rotation & Entropy:** Supports multiple active verification keys via `verification_keys={kid: key}` while signing new records with `signing_key_id`. Keys require `>= 32` chars, no edge whitespace, and `>= 8` distinct characters.
- **Pre-Sign DB Verification:** `record_decision_in_session` locks `ProductionRun FOR UPDATE` and verifies `run.channel_id == bundle.channel_id` and `artifact.sha256_hash == bundle.video_sha256` before writing a signature.

### E. Artifact Storage (`adapters/storage/`)
- **Local Adapter:** Rejects any symlink segment inside `root_dir` before path resolution (stopping intra-root symlink swaps), enforces `>= 32`-char `url_signing_key`, provides `verify_presigned_url_signature()`, and uses atomic hardlink/replace + `fsync` + POSIX directory `fsync`.
- **S3 / Silo Adapter:** Uses server-side `ChecksumAlgorithm="SHA256"` + `IfNoneMatch="*"` for both single-PUT and multipart uploads, aborts failed/conflicting multipart uploads cleanly, and verifies downloads atomically before `replace()` + POSIX dir `fsync`.

### F. CI/CD & December 8, 2026 Run Verification
- Independently verified historical Run [`48145706347`](https://github.com/sreevatsa3537/Automated-Social-Media/actions/runs/48145706347) (PR #3): Ruff failed on 8 errors (including unused `noqa` directives in `tests/security/test_storage_safety.py`), and the integration job failed pulling `minio/minio:latest` / `minio/mc:latest` after upstream Docker Hub removals.
- Those immediate failures were cleared across PRs #4–#5; this audit additionally hardens `docs/ci/github-actions-ci.yml` to require `uv.lock`, declare `permissions: contents: read`, and fail CI if any integration test is silently skipped (requires a 1-command local Git push to `.github/workflows/ci.yml` due to GitHub App `workflow` token scope).

---

## 4. End-to-End Product Architecture Review (Phases 4–6)

1. **Media Production Pipeline (Phase 4 — Missing):**
   - Implement `src/media_platform/production/` behind clean ports (`TTSProviderPort`, `AlignmentPort`, `VisualProviderPort`) consuming **only** `ProductionPackageV1` and emitting verified MP4 + `AssetManifestV1`.
   - Stages: `ScenePlanner` -> local `Kokoro-82M`/`Piper` TTS (`.wav`) -> `faster-whisper` word-level timestamps -> deterministic `.ass` subtitle compiler (`MarginV >= 420`, sanitized text, zero `drawtext` interpolation) -> two-pass `-14 LUFS` EBU R128 sidechain mix -> `FFmpeg` `subprocess.run(list[str], shell=False, timeout=...)` with `h264_qsv` (fallback `libx264`) -> `TechnicalQAGate` (`ffprobe` stream/duration/sync delta `< 100ms`, `ebur128`, `blackdetect`, `silencedetect`).
2. **Human Approval Console (Phase 5 — Missing):**
   - FastAPI + Jinja2 + HTMX under `src/media_platform/web/` (no React SPA until Phase 12).
   - Must enforce session/HTTP authentication mapped to `AUTHORIZED_REVIEWERS`, CSRF protection, pending-review queue, presigned MP4 preview + full `PublishBundle` metadata display, approve/reject actions delegating exclusively to `ApprovalService.record_decision_in_session()`, approval history, and `AuditEvent` viewer.
3. **Official Social Publishers & Crash-Safe Reconciliation (Phase 6 — Missing):**
   - Official APIs only: **YouTube Data API v3** (`videos.insert` resumable upload with `containsSyntheticMedia=True`) and **Instagram Graph API** (container creation -> status poll -> `media_publish`).
   - New DB tables (Migration `004`): `publication_records` (unique `(workspace_id, production_run_id, platform, channel_id)`, `idempotency_key`, `resumable_upload_uri`, `remote_media_id`, `status` in `PENDING_UPLOAD / UPLOADING / REMOTE_PROCESSING / PUBLISHED / RECONCILE_REQUIRED / FAILED`) and `analytics_snapshots`.
   - **Crash-Safe Reconciliation Protocol:** Before initiating any new `videos.insert` (1,600 YouTube quota units), persist `status='UPLOADING'` + `resumable_upload_uri`. If the worker crashes after HTTP 200 from YouTube/Instagram before committing `PUBLISHED`, the recovery reconciler queries the `resumable_upload_uri` (HTTP `308` / completion check) or searches the channel's recent uploads by embedded idempotency/run reference before ever retrying an upload.
   - OAuth refresh tokens stored encrypted at rest strictly inside the Control Plane — never accessible to media workers.
4. **Analytics (Phase 6/8 — Missing):**
   - Strictly separate **observed API metrics** (`views`, `likes`, `comments`, `shares`, `averageViewDuration`, `averageViewPercentage`, YouTube Analytics `engagedViews` / retention curve where exposed, IG `reach` / `plays` / `saved`) from **platform-unavailable or derived metrics** (never fabricate `viewed_vs_swiped` if an API endpoint does not expose it — store nullable columns with `metric_source` metadata).
