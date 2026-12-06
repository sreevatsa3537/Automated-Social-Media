# CLAUDE.md — Project Guardrails & Operating Instructions

## 1. Project Mission & Current Architecture
Proprietary **Python 3.12 modular monolith** (`src/media_platform/`) for an autonomous AI media production platform (initially serialized psychological thriller Shorts on YouTube & Instagram; scaling later to multi-engine, multi-laptop execution, and SaaS).

**Progressive Disclosure — Read Detailed Specs Before Changing Core Boundaries:**
- System topology & phased gates: `docs/architecture/system_diagrams.md`
- Plane ownership & authority hierarchy: `docs/architecture/component_matrix.md`
- Architectural Decision Records: `docs/architecture/ADR-001-five-plane-monolith.md`, `ADR-002-postgres-from-day-one.md`, `ADR-003-defer-rust-and-n8n.md`
- Risk register & failure mitigations: `docs/architecture/risk_register.md`

## 2. Five-Plane Boundaries (Never Violate)
1. **Control Plane (`src/media_platform/control/`, `web/`):** KIOSK policy supervisor, budget enforcement, PostgreSQL job leases + monotonic `fencing_token`, worker registry, and cryptographic `SHA-256` human approvals. Never run FFmpeg encodes or raw LLM loops in web request threads.
2. **Content Plane (`src/media_platform/engines/`):** `FictionEngine` (relational Story Bible + character epistemic state) and future `TrendEngine`. Must emit ONLY the engine-agnostic `ProductionPackage` contract (`contracts/`). Zero imports from `production/` or `adapters/publishers/`.
3. **Production Plane (`src/media_platform/production/`):** Shared deterministic media pipeline (`ScenePlanner`, `Kokoro-82M`/`Piper` TTS, `faster-whisper` forced alignment, mobile-safe `.ass` subtitles with `MarginV >= 420`, two-pass `-14 LUFS` sidechain audio mix, `FFmpeg` 2.5D renderer, `ffprobe` QA gate). Consumes only `ProductionPackage`.
4. **Data Plane (`src/media_platform/db/`, `adapters/storage/`):** PostgreSQL 16 (system of record + transactional `SKIP LOCKED` job queue) and S3-compatible MinIO/R2 (content-addressed artifacts). Every core table includes `workspace_id` from Migration 001 for future RLS tenancy.
5. **External Integration Plane (`src/media_platform/ports/`, `adapters/`):** Every LLM, TTS, visual, storage, and publishing provider sits behind a Python `Protocol`. No vendor SDK imports inside domain logic.

## 3. Hard Security, Budget & Reliability Invariants
- **No Silent Paid Inference:** `ALLOW_PAID_INFERENCE` defaults to `False` and `DAILY_BUDGET_USD` defaults to `0.00`. Every external inference call must pass `BudgetPolicyEnforcer` before opening a socket; fallback retries must re-check authorization.
- **Zero Shell Injection:** `shell=True` and `os.system()` are strictly forbidden (`ruff` `S602`/`S605`). Invoke `ffmpeg`/`ffprobe` only via `subprocess.run(list[str], shell=False, timeout=...)`. Never interpolate LLM text into FFmpeg `drawtext`; write sanitized `.ass` files instead.
- **Path Safety:** Resolve all filesystem paths with `safe_resolve_path(base_dir, target)` (`pathlib.Path.resolve()` + `is_relative_to()`). Never hardcode `\` path separators.
- **Secret Hygiene:** Use `pydantic.SecretStr` for all secrets/DSNs. Never read, print, or commit `.env`, OAuth tokens, or client secrets.
- **Cryptographic Publish Lock:** No public upload may execute unless the live MP4 `SHA-256` matches an active, non-invalidated `approval_records.approved_video_sha256`.
- **Idempotency & Fencing:** Every job uses a unique `idempotency_key` and monotonic `fencing_token`. Stale worker heartbeats/commits must raise `SecurityViolationError`.
- **Deterministic First:** Use deterministic Python checks (word counts, epistemic DB queries, regex cliche blocklists, `ffprobe` metrics) before spending LLM tokens.
- **Git Hygiene:** Git stores ONLY code and versioned config — never generated `.mp4`/`.wav`/`.png` media, `.env` secrets, SQLite files, or mutable worker state.

## 4. Forbidden & Phase-Gated Technologies
- **Permanently Banned:** `SQLite` (rejected by ADR-002), `n8n` (split-brain), `MoviePy` (use direct FFmpeg filtergraphs), `Blender`, offline `IndexedDB/Service Worker` PWA.
- **Do NOT Add Prematurely:** `Redis`/`Dramatiq` (Phase 10), `Rust` KIOSK binary / `Prometheus` / `Grafana` / `LangGraph` (Phase 11), `React`/`TypeScript` SPA (Phase 12 — use FastAPI + Jinja2 + HTMX in Phase 5), `Kubernetes` (Phase 13).

## 5. Development Workflow & Mandatory Verification Commands
- **Host Constraints:** Windows 11 (Intel Core Ultra 9 285H, Intel Arc `h264_qsv`, 32 GB RAM). Run Python natively in the existing `.venv` using `uv`; run only PostgreSQL 16 + MinIO in Docker Compose.
- **Never Mark a Task Done Without Running All Checks:**
  ```powershell
  uv run --active ruff check src tests scripts
  uv run --active mypy src
  uv run --active pytest tests/unit
  ```
- **Database Migrations:** Always generate explicit Alembic migrations under `src/media_platform/db/migrations/versions/` and test both `upgrade head` and `downgrade -1` before merging.
- **Non-Destructive Git:** Never force-push, rewrite shared history, or overwrite/delete existing user files without explicit approval.
