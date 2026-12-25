# Remediation & Product Completion Roadmap

*Last updated: 2026-12-25 following Milestone M3 (Phase 4A merged in PR #10; Phase 4B worker runtime & local media adapters in PR #11).*

---

## Milestone M1 — Foundation Stabilization & Audit Closure (Completed — PR #7)

**Status:** Merged to `main` (`18b2dd3`).
- [x] Remediated all verified P0/P1 defects in `PostgresJobQueue`, `BudgetPolicyEnforcer`, `ApprovalService`, `PostgresStoryBibleRepository`, LLM adapters/cache, storage adapters, logging, and DB session pools.
- [x] Added Alembic Migration `003_audit_hardening` and unit, security, concurrency, and live PostgreSQL 16 regression suites.
- [x] Hardened `.github/workflows/ci.yml` (frozen `uv.lock`, `permissions: contents: read`, JUnit zero-skip verification).

---

## Milestone M2 — Control Plane & Operational Stabilization (Completed — PR #8 & PR #9)

**Status:** Merged to `main` (`2e4ed09` & `f166f2c`).
- [x] `WorkerRegistryService` (`control/workers.py`): salted `scrypt` 256-bit bearer tokens, `FOR SHARE`/`FOR UPDATE` serialized authentication, explicit status transition policy blocking direct unquarantine, atomic `unquarantine_worker_with_token_rotation()`, irreversible `permanently_revoke_worker()`, DB-clock stale reaping, and separation of Control-Plane verified `capabilities` vs. worker-reported `declared_capabilities`.
- [x] `ProductionRunLifecycleService` (`control/runs.py`): explicit state machine, mandatory cryptographic HMAC verification via `ApprovalService` (zero public bypass parameter), automatic approval invalidation on rework/departure from `APPROVED`, and receipt-gated idempotent `record_publication()` replacing generic `PUBLISHED` transitions.
- [x] Structured telemetry (`core/logging.py`, `control/*`, `engines/fiction/engine.py`) with `bind_log_context`, inline KV/scrypt secret redaction, and `jobs.last_error` scrubbing.
- [x] `PlatformContainer` composition root (`runtime/container.py`) with AST boundary enforcement, production mock-provider blocking across `extra_providers`, and wired `ApprovalService`.

---

## Milestone M3 — Phase 4 Deterministic Media Production Pipeline & Worker Runtime (Completed — PR #10 & PR #11)

**Status:** Phase 4A merged in PR #10 (`cdf7cbd`); Phase 4B in PR #11 (`feat/phase4b-worker-and-local-media-adapters`).
- [x] Defined media ports in `src/media_platform/ports/media.py` (`TTSProviderPort`, `ForcedAlignmentPort`, `VisualGeneratorPort`, `BGMProviderPort`).
- [x] Implemented `src/media_platform/production/` consuming strictly `ProductionPackageV1`:
  - `ScenePlanner` + zero-drift `resolve_scene_timings` / `compute_xfade_offsets`.
  - Sanitized `.ass` subtitle compiler enforcing `MarginV >= 420` (zero `drawtext`).
  - Two-pass FFmpeg `-14 LUFS` EBU R128 sidechain-ducked audio mixer (`FFmpegAudioMixer`).
  - Deterministic 9:16 1080x1920 `FFmpegRenderer` (`h264_qsv` primary -> `libx264` fallback, `shell=False`).
  - Automated `TechnicalQAGate` (`ffprobe`, `< 100ms` A/V sync, `ebur128`, `blackdetect`, `silencedetect`).
  - `MediaProductionPipeline` emitting verified MP4 + `AssetManifestV1` + content-addressed uploads.
- [x] Implemented local media adapters (`adapters/media/`): deterministic zero-cost synthetic suite, `PiperTTSAdapter`, `KokoroOnnxTTSAdapter`, and `FasterWhisperAlignmentAdapter`.
- [x] Implemented single-laptop `MediaRenderWorker` (`src/media_platform/worker/`) with hardware capability probing (`probe_worker_hardware`), disk admission guard, serialized authenticated job claims, background lease heartbeats + cancellation handling, atomic Unit-of-Work `Artifact` + `complete_job_in_session` + `AWAITING_APPROVAL` commits, and guaranteed scratch cleanup.
- [x] Verified end-to-end live PostgreSQL 16 + S3/Silo + FFmpeg integration tests and stale-lease rollback safety.

---

## Milestone M4 — Phase 5 Human Approval Console (FastAPI + Jinja2 + HTMX) (Next)

**Scope:**
- Implement `src/media_platform/web/` (Control Plane UI; never runs FFmpeg or LLM loops in request threads).
- Reviewer authentication (Argon2/scrypt-hashed credentials or signed session cookie) mapped strictly to `AUTHORIZED_REVIEWERS` + CSRF tokens on all POST forms.
- Views: pending review queue (`AWAITING_APPROVAL`), HTML5 MP4 video preview served via short-lived presigned URL (`ObjectStoragePort.generate_presigned_url` / local HMAC verifier), full `PublishBundle` metadata preview, approve/reject buttons calling `ApprovalService.record_decision_in_session()` + `ProductionRunLifecycleService.transition_run_in_session()`, approval history, and `AuditEvent` log viewer.

**Acceptance Criteria:**
- Security tests verifying unauthenticated users, unauthorized reviewers, and missing CSRF tokens receive HTTP 401/403.
- Approving a run creates a signed `v2` `ApprovalRecord` verified by `ApprovalService.verify_publish_authorization()`.
- Editing title/description/tags after approval invalidates the active approval and blocks publish.

---

## Milestone M5 — Phase 6 Official Publishers, Crash Reconciliation & Analytics

**Scope:**
- Alembic Migration `004_publishing_and_analytics`:
  - `publication_records` (composite workspace/run/channel FKs, `platform`, `idempotency_key`, `resumable_upload_uri`, `remote_media_id`, `status`, `quota_units_used`, `published_at`).
  - `analytics_snapshots` (observed platform metrics + nullable fields + `metric_source`).
  - Encrypted Control-Plane OAuth credential store (never exposed to workers).
- Official adapters under `src/media_platform/adapters/publishers/`:
  - **YouTube Data API v3:** OAuth2 refresh, resumable `videos.insert` (`HTTP 308` byte-offset resume), `containsSyntheticMedia=True`, quota ledger (10,000 units/day cap).
  - **Instagram Graph API:** Container creation -> status polling -> `media_publish` with rate-limit backoff.
- **Pre-Publish Gate & Reconciliation:**
  - Every publish job re-hashes live MP4 bytes and calls `ProductionRunLifecycleService.record_publication_in_session()` (which verifies `ApprovalService` HMAC + exact revision + `PublicationReceipt`) atomically with `publication_records`.
  - Crash recovery reconciles `UPLOADING`/`RECONCILE_REQUIRED` rows against `resumable_upload_uri` / remote channel listing before ever issuing a duplicate `videos.insert`.
- Analytics poller separating observed API metrics (`views`, `likes`, `comments`, `averageViewDuration`, `reach`) from unavailable metrics (stored as `NULL`, never fabricated).

**Acceptance Criteria:**
- Fault-injection integration tests proving: (1) tampered MP4 or edited metadata aborts before opening an upload socket, (2) crash after remote HTTP 200 reconciles without double-publishing, (3) YouTube quota cap blocks excess uploads cleanly.
- Sandbox end-to-end upload verified with manual OAuth credentials.

---

## Milestone M6 — Operational Readiness & Measured Scale (Phases 7–13)

**Scope (Gate-Controlled per ADR-003):**
- **Phase 7–8:** Staged daily batch scheduler (3–5 Shorts/day), scratch & unapproved S3 garbage collector, disk admission guard (`>= 10 GB` free), 9 operational KPIs, retention diagnostics.
- **Phase 9–10:** Trend Engine (same `ProductionPackageV1` contract) + Control Plane HTTP Worker API (removes direct `DATABASE_URL` access from remote laptops; revocable worker tokens).
- **Phase 11–13:** Prometheus/Grafana observability, PostgreSQL `FORCE ROW LEVEL SECURITY` with non-owner DB role, KMS secret vault, React/TS customer portal, and Kubernetes/Redis/Rust **only** if measured telemetry crosses defined bottleneck thresholds.
