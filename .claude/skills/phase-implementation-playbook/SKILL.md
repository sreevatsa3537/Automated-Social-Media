---
name: phase-implementation-playbook
description: Autonomous engineering build playbook for upcoming milestones — Phase 5 (FastAPI + Jinja2 + HTMX Human Approval Console), Phase 6 (Official YouTube & Instagram Publishers + Analytics), and Gate-Controlled Phases 7–13. Load when starting a new phase or milestone.
---

# Upcoming Phase Implementation Playbook

Use this playbook to implement the next milestones cleanly without violating the five-plane architecture, security invariants, or ADR-003 technology gates.

---

## Phase 5 — Human Approval Console (`src/media_platform/web/`) [NEXT MILESTONE — M4]

### Technology Stack (Locked by ADR-001 & ADR-003)
- **FastAPI + Jinja2 + HTMX** (server-rendered HTML, zero React/TypeScript SPA until Phase 12).
- Add `fastapi`, `uvicorn`, `jinja2`, `python-multipart` to `pyproject.toml` and regenerate `uv.lock` via `uv lock` (keep `uv sync --frozen --dev` passing).
- Do **NOT** run FFmpeg encodes, TTS synthesis, or LLM loops inside FastAPI request threads.

### Required Module Layout (`src/media_platform/web/`)
- `app.py` — FastAPI application factory `create_approval_app(container: PlatformContainer) -> FastAPI`.
- `auth.py` — Reviewer authentication strictly mapped to `settings.authorized_reviewers` (HttpOnly, SameSite=Lax, Secure-in-prod session cookie signed with HMAC; fail-closed if `AUTHORIZED_REVIEWERS` is empty in staging/prod).
- `csrf.py` — Per-session synchronizer CSRF token validated in constant time on every `POST`/`PUT`/`DELETE` route (including HTMX form submissions).
- `routes.py` — HTML + HTMX endpoints:
  - `GET /health` — DB & storage readiness probe (no secret leakage).
  - `GET /login`, `POST /login`, `POST /logout` — Reviewer login/logout.
  - `GET /` & `GET /runs` — Pending `AWAITING_APPROVAL` queue + run status filter (scoped by `workspace_id`).
  - `GET /runs/{run_id}` — Detailed review view showing:
    - Short-lived presigned MP4 video player (`generate_presigned_url(..., expires_in_seconds=900)`).
    - Visual contact sheet preview (`contact_sheet` artifact presigned URL).
    - Multimodal `BatchVisualQAReport` (`visual_qa_report` / `run.qa_report["visual_qa"]`) showing `PASS`/`FAIL`/`NEEDS_HUMAN_REVIEW`/`UNVERIFIED` verdicts and regeneration counts.
    - Full `PublishBundle` metadata (title, description, tags, `contains_synthetic_media`, `video_sha256`, `manifest_sha256`).
    - Automated `TechnicalQAReport` & `VisualValidationSummary` breakdown.
    - Review timer (`review_duration_sec`) + Approve / Reject (`REJECTED_SCRIPT`, `REJECTED_VISUALS`, `REJECTED_AUDIO`, `REJECTED_OTHER`) forms with mandatory notes on rejection.
  - `POST /runs/{run_id}/decision` — Atomic transaction calling `ApprovalService.record_decision_in_session()` + `ProductionRunLifecycleService.transition_run_in_session()` (`APPROVED` on approval, unlocking Episode `N+1` in `AutonomousFilmOrchestrator`; rework/requeue or `FAILED` on rejection).
  - `GET /audit` — Read-only recent `audit_events` viewer (workspace-scoped).
- `templates/` — Clean Jinja2 + HTMX templates (auto-escaping enabled; zero `|safe` on untrusted text).
- `scripts/run_approval_console.py` — Localhost-bound (`127.0.0.1:8000`) Uvicorn launcher.

### Phase 5 Mandatory Tests (`tests/unit/web/`, `tests/security/`, `tests/integration/`)
- Unauthorized reviewer rejected (`403`).
- Missing or invalid CSRF token rejected (`403`).
- Tampered MP4 or modified `PublishBundle` title fails HMAC verification and blocks approval.
- Live PostgreSQL + S3/Silo end-to-end test: rendered run -> `GET /runs/{id}` -> `POST /runs/{id}/decision` (`APPROVED`) -> verifies signed `v2` `ApprovalRecord` + `ProductionRun.status == APPROVED` + `AuditEvent`.

---

## Phase 6 — Official Social Publishing & Analytics (Milestone M5)

### Required Database Migration (`005_publishing_and_analytics`, revises `004_continuity_voice_film_cap`)
*(Keep revision ID `<= 32` characters for `alembic_version.version_num VARCHAR(32)`.)*
- `publication_records` (composite workspace FK, unique `(workspace_id, platform, idempotency_key)`, `resumable_upload_uri`, `external_video_id`, `published_at`, `status`).
- `analytics_snapshots` (observed-only metrics: views, viewed-vs-swiped %, avg view duration, likes, comments; immutable time-series rows).
- Encrypted Control-Plane OAuth credential store (`channel_oauth_credentials`, encrypted with `APPROVAL_SIGNING_KEY`/KMS; **never** readable by workers).

### Adapters (`src/media_platform/adapters/publishers/` & `ports/publishing.py`)
- **`YouTubeDataAPIPublisher`:** Official YouTube Data API v3 `videos.insert` resumable upload, `containsSyntheticMedia=True`, 10,000 units/day quota guard (1,600 units/upload), HTTP `308` byte-offset resume, crash-safe reconciliation before starting a new insert.
- **`InstagramGraphPublisher`:** Official Instagram Graph API container creation + polling + publish.
- **Pre-Publish Cryptographic Gate:** Before opening an upload socket, download/stream MP4, recompute live SHA-256, verify active HMAC `ApprovalRecord` via `ApprovalService`, upload, and commit `PUBLISHED` exclusively via `ProductionRunLifecycleService.record_publication()`.

---

## Phases 7–13 — Gate-Controlled Scale Roadmap (ADR-003)

Do **NOT** implement premature infrastructure until the corresponding measured gate is crossed:
- **Phase 7 (Daily Operations):** Staged batch scheduler (3–5 Shorts/day) calling `AutonomousFilmOrchestrator`, scheduled `ArtifactGarbageCollector` + scratch cleanup, 9 daily KPI queries.
- **Phase 8 (Quality Intelligence):** 3-second hook vs. body retention diagnostics proposing human-gated editorial playbook updates.
- **Phase 9 (Multi-Engine — Gate: 14d @ 3–5/day, >= 70% approval):** Add `TrendEngine` (`src/media_platform/engines/trend/`) emitting `ProductionPackageV1`/`V2` with sanitized sources & citations.
- **Phase 10 (Multi-Laptop Fleet — Gate: single-laptop render > 90 min/day):** Control Plane HTTP Worker API (remote workers never hold `DATABASE_URL` or OAuth tokens) + optional Redis/Dramatiq behind `TaskQueuePort`.
- **Phase 11–13 (KIOSK Hardening, SaaS & HA — Gate: 3+ paying pilots / 10+ nodes):** Prometheus/Grafana, PostgreSQL `FORCE ROW LEVEL SECURITY`, KMS, React customer portal, Kubernetes.
