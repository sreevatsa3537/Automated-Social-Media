# CLAUDE.md - Project Guardrails & Operating Instructions

## 1. System Mission & Architecture Specs
Proprietary **Python 3.12 modular monolith** (`src/media_platform/`) for an autonomous AI media production platform (serialized psychological thriller Shorts on YouTube & Instagram first; later multi-engine, multi-laptop execution, and SaaS).

**Read Detailed Architecture Specs Before Modifying Core Boundaries:**
- Five-plane topology & gates: `docs/architecture/system_diagrams.md`
- Plane responsibilities & authority hierarchy: `docs/architecture/component_matrix.md`
- ADRs: `docs/architecture/ADR-001-five-plane-monolith.md`, `ADR-002-postgres-from-day-one.md`, `ADR-003-defer-rust-and-n8n.md`
- Risk register: `docs/architecture/risk_register.md`

## 2. Five-Plane Boundaries (Enforced by `tests/unit/test_architecture_boundaries.py`)
1. **Control Plane (`src/media_platform/control/`, `web/`):** KIOSK supervision, budget enforcement, PostgreSQL DB-clock job leases + monotonic `fencing_token`, worker registry, and HMAC-signed Publish Bundle human approvals. Never run FFmpeg encodes or raw LLM loops in web threads.
2. **Content Plane (`src/media_platform/engines/`, `contracts/`):** `FictionEngine` and future `TrendEngine`. Emits ONLY versioned `ProductionPackageV1`. Zero imports from `production/` or `adapters/`.
3. **Production Plane (`src/media_platform/production/`):** Shared deterministic media pipeline producing verified MP4s and `AssetManifestV1` lineage records. Zero imports from `engines/`.
4. **Data Plane (`src/media_platform/db/`):** PostgreSQL 16 relational models with composite `(workspace_id, id)` foreign keys, `CHECK` constraints, and Alembic migrations.
5. **External Integration Plane (`src/media_platform/ports/`, `adapters/`):** Typed `Protocol` contracts (`ports/`) and vendor adapters (`adapters/`, including `S3MinioStorageAdapter` and `LocalObjectStorageAdapter`). `ports/` and `contracts/` NEVER import `adapters/`, `db/`, `control/`, `engines/`, or `production/`.

*Execution Runtime Note: `worker/` is a process runtime executing Control and Production jobs, not a 6th architectural plane.*

## 3. Hard Security, Budget & Reliability Invariants
- **No Silent Paid Inference:** `ALLOW_PAID_INFERENCE=false` and `DAILY_BUDGET_USD=0.00` by default. Concurrent paid calls MUST use two-phase PostgreSQL reservations (`RESERVED -> SETTLED`) before opening a socket and fail closed on unknown pricing or ambiguous timeouts.
- **PostgreSQL Clock & Unit-of-Work Leases:** All lease expiries and verifications use PostgreSQL server `NOW()`. Downstream `Artifact` / `ProductionRun` writes MUST share the caller's `Session` and verify active lease + `fencing_token` atomically.
- **Composite Tenant Integrity:** Every tenant-owned table enforces composite `(workspace_id, id)` foreign keys; job `idempotency_key` is scoped to `(workspace_id, job_type, idempotency_key)`.
- **Defense-in-Depth Human Approval:** Publishing requires (1) MP4 SHA-256 integrity, (2) full `PublishBundle` SHA-256 integrity (title/description/tags/channel/disclosure), (3) Control-Plane-only HMAC-SHA256 `approval_signature`, and (4) authorized `reviewer_id`. Workers NEVER hold signing keys or publishing OAuth tokens.
- **Zero Shell Injection:** `shell=True` and `os.system()` are banned (`ruff` `S602`/`S605`). Invoke `ffmpeg`/`ffprobe` only via `subprocess.run(list[str], shell=False, timeout=...)`. Never interpolate LLM text into `drawtext`.
- **Path & Storage Safety:** Resolve local paths via `safe_resolve_path(base_dir, target)` (rejecting absolute paths, symlinks escaping root, null bytes, and Windows reserved device names). Validate object keys via `validate_object_key()`, upload with server-side `ChecksumSHA256` + `IfNoneMatch="*"`, and stage downloads via atomic temp file + `Path.replace()`.
- **Secret Hygiene:** Use `pydantic.SecretStr`. `_redact_secrets` MUST run AFTER `format_exc_info` and recursively scrub URL passwords, Bearer headers, presigned URL signatures, and nested dicts while preserving `fencing_token` and LLM token counts.
- **Localhost Infrastructure:** Local Docker Compose ports MUST bind exclusively to `127.0.0.1`. Placeholder credentials are rejected automatically in `staging` and `production`.

## 4. Permanently Banned vs. Gate-Deferred Technologies
- **Permanently Banned:** `SQLite` (ADR-002), `n8n` (split-brain), `MoviePy`, `Blender`, offline `IndexedDB/Service Worker` PWA.
- **Deferred Until Measured Gate:** Control Plane HTTP Worker API (Phase 10, removes direct Postgres access from remote laptops), `Prometheus`/`Grafana` (Phase 11), `React`/`TypeScript` SPA & PostgreSQL `FORCE ROW LEVEL SECURITY` (Phase 12), `Kubernetes` (Phase 13). `Redis` and `Rust` are **NOT automatic phase mandates** - adopt only if measured telemetry proves PostgreSQL polling or Python control-plane overhead is a real bottleneck.

## 5. Mandatory Verification Commands
Never mark a task complete without running:
```powershell
uv run --active ruff check src tests scripts
uv run --active mypy src
uv run --active pytest tests/unit tests/security
```
For database or storage changes, also verify Alembic `upgrade head` -> `downgrade base` -> `upgrade head` and `RUN_INTEGRATION_TESTS=1 uv run --active pytest tests/integration`.
