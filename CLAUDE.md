# CLAUDE.md — Architectural & Engineering Guardrails

## 1. System Identity
Proprietary Python 3.12 modular monolith for an autonomous AI media production platform (initially serialized psychological thriller Shorts, scaling to multi-engine, multi-laptop execution, and eventual SaaS).

## 2. Five-Plane Architecture (Strict Boundaries)
- **Control Plane (`control/`, `web/`):** KIOSK policy supervisor, budget enforcement, job leases/fencing tokens, human approval (`SHA-256` hash lock), worker registry. Never runs heavy media encoding or raw LLM loops in web request threads.
- **Content Plane (`engines/`):** `FictionEngine` (relational Story Bible + epistemic state) and future `TrendEngine`. Must emit only the engine-agnostic `ProductionPackage` contract (`contracts/`). Zero coupling to FFmpeg or platform publishers.
- **Production Plane (`production/`):** Shared deterministic pipeline (ScenePlanner, Kokoro/Piper TTS, `faster-whisper` forced alignment, `.ass` subtitles, two-pass `-14 LUFS` sidechain audio mix, FFmpeg renderer, `ffprobe` QA gate). Consumes only `ProductionPackage`.
- **Data Plane (`db/`, `adapters/storage/`):** PostgreSQL 16 (system of record + transactional job queue) and S3-compatible MinIO/R2 (content-addressed artifacts). Git NEVER stores media, secrets, local DBs, or worker state.
- **External Integration Plane (`ports/`, `adapters/`):** All LLMs, TTS, visual generators, storage, and YouTube/Instagram APIs sit behind Python `Protocol` interfaces.

## 3. Hard Security, Budget & Reliability Rules
- **No Silent Paid Inference:** `ALLOW_PAID_INFERENCE` defaults to `False`. Every external LLM/image/TTS call must pass through `BudgetPolicyEnforcer` before opening a network socket.
- **Zero Shell Injection:** `shell=True` and `os.system()` are strictly banned (`ruff` S602/S605). Invoke `ffmpeg`/`ffprobe` exclusively via `subprocess.run(list[str], shell=False, timeout=...)`. Never interpolate LLM text into FFmpeg `drawtext` filters—write sanitized `.ass` files instead.
- **Path Safety:** Resolve all file paths with `pathlib.Path.resolve()` and verify `is_relative_to(base_dir)` before reads or writes. Never hardcode Windows `\` separators.
- **Secret Hygiene:** Use `pydantic.SecretStr` for all credentials. Never dump raw secrets into `structlog` or exception messages.
- **Cryptographic Approval Lock:** No public upload may proceed unless live MP4 `SHA-256` matches an active `approval_records.approved_video_sha256`.
- **Idempotency & Fencing:** Every job uses an `idempotency_key` and monotonic `fencing_token`. Stale worker commits must be rejected.
- **Deterministic First:** Prefer deterministic Python rules (word counts, epistemic state queries, regex cliche checks, `ffprobe` validation) over LLM calls wherever possible.

## 4. Forbidden Premature Technologies (Do Not Introduce Without Phase Gate)
- **Permanently Banned:** `SQLite` (use PostgreSQL 16 from Day 1), `n8n` (use Python schedulers), `MoviePy` (use direct FFmpeg filtergraphs), `Blender`, offline `IndexedDB/Service Worker` PWA.
- **Deferred Until Phase Gate:** Do NOT introduce `Redis`/`Dramatiq` (until Phase 10), `Rust`/`Prometheus`/`Grafana`/`LangGraph` (until Phase 11), `React`/`TypeScript` (until Phase 12), or `Kubernetes` (until Phase 13).

## 5. Coding & Verification Standards
- **Python 3.12+, `uv` only** (`uv sync --frozen`, `uv run ...`). Never invent unpinned dependencies.
- **Strict Typing & Schemas:** Pydantic v2 strict models, SQLAlchemy 2.0 typed mappings, `mypy --strict` clean.
- **No Unchecked Edits:** Every new module requires unit tests in `tests/unit/` (zero network/DB). Run `uv run ruff check src tests scripts`, `uv run mypy src`, and `uv run pytest` before marking any task complete.
- **Non-Destructive Git:** Never force-push, rewrite history, or delete existing user files without explicit approval.
