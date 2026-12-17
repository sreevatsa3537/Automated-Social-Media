# Remediation & Product Completion Roadmap

*Last updated: 2026-12-17 following the full adversarial audit of `main` (`4184744`) and PR #7 remediations.*

---

## Milestone M1 — Foundation Stabilization & Audit Closure (Immediate / Current PR #7)

**Scope:**
- Remediate all verified P0/P1 defects in `PostgresJobQueue`, `BudgetPolicyEnforcer`, `ApprovalService`, `PostgresStoryBibleRepository`, LLM adapters/cache, storage adapters, logging, and DB session pools.
- Add Alembic Migration `003_audit_hardening` and full unit, security, concurrency, and live PostgreSQL 16 regression suites.
- Sync `.github/workflows/ci.yml` locally from `docs/ci/github-actions-ci.yml` (`workflow` Git scope).

**Acceptance Criteria:**
- [ ] PR #7 passes all GitHub Actions jobs (`ruff check`, `mypy src`, `pytest tests/unit tests/security`, Alembic `001 -> 002 -> 003 -> base -> 003`, `pytest tests/integration` with zero skipped tests).
- [ ] `.github/workflows/ci.yml` updated locally to enforce `uv.lock`, `permissions: contents: read`, and JUnit zero-skip verification.
- [ ] Optional P3 hygiene: pin verified `pgsty/silo@sha256:...` digest in `docker/docker-compose.infra.yml` and remove unused `tenacity` via `uv remove tenacity && uv lock`.

---

## Milestone M2 — Short-Term Control Plane & Operational Stabilization (Pre-Phase 4)

**Scope:**
- Implement `WorkerRegistryService` (`src/media_platform/control/workers.py`): worker registration, Argon2/SHA-256 token verification, capability updates, `ONLINE/DRAINING/OFFLINE/QUARANTINED` transitions, and stale-heartbeat offline reaper.
- Implement explicit `ProductionRun` state-machine transitions (`CREATED -> SCRIPTING -> PRODUCING_ASSETS -> RENDERING -> QA_CHECK -> AWAITING_APPROVAL -> APPROVED -> PUBLISHED | FAILED | PAUSED_BUDGET_LIMIT`) with DB-backed `AuditEvent` logging.
- Instrument `control/` and `engines/` with structured `structlog` events + `contextvars` binding (`workspace_id`, `production_run_id`, `job_id`, `fencing_token`).
- Add a lightweight composition root (`src/media_platform/runtime/container.py`) wiring settings, DB pools, storage, budget enforcer, and LLM providers cleanly.

**Acceptance Criteria:**
- Unit + live PostgreSQL 16 integration tests for worker auth, quarantine revocation, and illegal `ProductionRun` state transition rejection.
- Every job claim/heartbeat/complete/fail and budget reserve/settle emits structured JSON logs with zero secret leakage.

---

## Milestone M3 — Phase 4 Deterministic Media Production Pipeline

**Scope:**
- Define ports in `src/media_platform/ports/media.py` (`TTSProviderPort`, `ForcedAlignmentPort`, `VisualGeneratorPort`).
- Implement `src/media_platform/production/` consuming **strictly** `ProductionPackageV1`:
  1. `ScenePlanner`: maps `SceneDirective` beats into deterministic audio/visual build plans.
  2. Local TTS adapter (`Kokoro-82M` / `Piper` ONNX) producing normalized 48 kHz mono `.wav` stems.
  3. `faster-whisper` word-level timestamp alignment producing word-timed JSON.
  4. `.ass` subtitle compiler enforcing `MarginV >= 420` (Shorts/Reels safe zone), strict text sanitization (never `drawtext`), and word-highlight timing.
  5. Two-pass FFmpeg audio mixer (`loudnorm` to `-14.0 +/- 1.0 LUFS`, `sidechaincompress` BGM ducking).
  6. 9:16 1080x1920 `FFmpeg` renderer (`subprocess.run(list[str], shell=False, timeout=...)`) with `h264_qsv` primary and `libx264` fallback + cumulative `xfade` offset math.
  7. `TechnicalQAGate`: `ffprobe` stream/codec/fps/resolution check, A/V sync delta `< 100ms`, `ebur128` loudness check, `blackdetect` & `silencedetect` failure thresholds.
  8. `AssetManifestV1` persistence + content-addressed upload to `ObjectStoragePort` + atomic Unit-of-Work `Artifact` + `complete_job_in_session()` commit.
- Implement single-laptop worker loop (`src/media_platform/worker/`) with hardware capability probe, periodic heartbeats, cancellation handling, and scratch directory cleanup.

**Acceptance Criteria:**
- End-to-end deterministic render test producing a real 9:16 MP4 from a `ProductionPackageV1` fixture passing `TechnicalQAGate` and emitting a valid `AssetManifestV1`.
- Zero `shell=True` or `drawtext` usage (`ruff S602/S605` + AST boundary tests green).
- Worker crash mid-render leaves zero corrupted destination artifacts and cleanly recovers on lease expiry.

---

## Milestone M4 — Phase 5 Human Approval Console (FastAPI + Jinja2 + HTMX)

**Scope:**
- Implement `src/media_platform/web/` (Control Plane UI; never runs FFmpeg or LLM loops in request threads).
- Reviewer authentication (Argon2-hashed credentials or OIDC/signed session cookie) mapped strictly to `AUTHORIZED_REVIEWERS` + CSRF tokens on all POST forms.
- Views: pending review queue (`AWAITING_APPROVAL`), HTML5 MP4 video preview served via short-lived presigned URL (`ObjectStoragePort.generate_presigned_url` / local HMAC verifier), full `PublishBundle` metadata preview, approve/reject buttons calling `ApprovalService.record_decision_in_session()`, approval history, and `AuditEvent` log viewer.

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
  - Every publish job re-hashes live MP4 bytes and calls `ApprovalService.verify_publish_authorization()` immediately before upload.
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
