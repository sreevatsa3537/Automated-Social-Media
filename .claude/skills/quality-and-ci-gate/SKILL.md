---
name: quality-and-ci-gate
description: Mandatory automated verification workflow (Ruff + Bandit, Mypy strict, AST architecture boundaries, unit/security suites, Alembic 001-004 round-trip, and zero-skip live Postgres 16 + S3/Silo + FFmpeg integration tests). Load before finishing any code edit, opening a PR, or diagnosing CI failures.
---

# Quality, Security & CI Verification Gate

Run these checks in exact order before declaring any change ready or pushing a PR. This mirrors `.github/workflows/ci.yml`.

## 1. Fast Local Gate (Zero DB / Zero Docker — Mandatory Always)

```powershell
# 1. Lint & Bandit security rules (S602/S605 shell=True, PTH pathlib, UP012, SIM, RUF)
uv run --active ruff check src tests scripts

# 2. Strict static typing across all src/ modules (pydantic.mypy plugin enabled)
uv run --active mypy src

# 3. Architecture AST boundaries + unit + security tests
uv run --active pytest tests/unit tests/security -v -rs
```

*(On Linux/macOS omit `--active` if not using an activated `.venv`.)*

## 2. Full Live Integration Gate (PostgreSQL 16 + S3/Silo + Alembic + FFmpeg)

Required whenever touching `db/`, `control/`, `adapters/storage/`, `production/`, `worker/`, `runtime/`, `engines/fiction/`, or `adapters/media/`:

```powershell
# 1. Ensure Docker Data Plane is running
docker compose -f docker/docker-compose.infra.yml up -d

# 2. Verify full reversible migration cycle (001 -> 004 -> base -> 004) and zero ORM drift
uv run --active alembic upgrade head
uv run --active alembic downgrade base
uv run --active alembic upgrade head

# 3. Execute live integration tests (CI fails if ANY test is skipped!)
$env:RUN_INTEGRATION_TESTS="1"
$env:TEST_DATABASE_URL="postgresql+psycopg://media_user:change_me_local_dev_only@127.0.0.1:5432/media_platform"
$env:S3_ENDPOINT_URL="http://127.0.0.1:9000"
$env:S3_BUCKET="media-artifacts"
$env:S3_ACCESS_KEY_ID="minioadmin"
$env:S3_SECRET_ACCESS_KEY="minioadmin_change_me"
uv run --active pytest tests/integration -v -rs
```

## 3. Common CI Failure Diagnostics & Prevention

- **Ruff `E501`:** Max line length is `110` characters across `src`, `tests`, AND `scripts` (including docstrings).
- **Ruff `UP012`:** Never pass `"utf-8"` to `.encode("utf-8")` on an f-string or string literal where UTF-8 is the default; use `.encode()`.
- **Ruff `SIM103` / `SIM401`:** Return boolean expressions directly and prefer `if mapping.get("key"):`.
- **Ruff `I001` / `RUF022`:** Keep imports sorted (including `__all__` in `__init__.py` modules).
- **Ruff `S602`/`S605` & `tests/security/test_production_safety.py`:** Never use `shell=True`, `os.system()`, or FFmpeg `drawtext`.
- **Mypy `--strict`:** All functions require complete parameter & return type annotations; use Python 3.12 PEP 695 generics (`def fn[T: BaseModel](...)`). Check exact keyword-only signatures (e.g., `detect_ffmpeg_version(ffmpeg_bin=...)`, `ArtifactRef(bucket=..., ...)`, `LLMResponse(raw_text=...)`).
- **Unit Runner Has No `ffprobe`:** Unit tests under `tests/unit/` must not invoke real `ffprobe`/`ffmpeg` subprocesses; inject a zero-ffprobe `VisualAssetValidator` test double when testing `MediaProductionPipeline` internals in unit tests.
- **Zero Live Paid/Gemini Calls in CI:** Never make live Gemini or paid API calls in unit or integration tests; mock `LLMProviderPort` / `StructuredLLMGeneratorPort` deterministically and keep `gemini_free` at `is_paid_tier=false`, `fallback_profiles=[]`.
- **Alembic Revision IDs:** PostgreSQL's `alembic_version.version_num` column is `VARCHAR(32)` — keep every migration revision ID `<= 32` characters (e.g., `004_continuity_voice_film_cap`).
- **Architecture Boundary Failures:** Check `tests/unit/test_architecture_boundaries.py` — never import `adapters/` from `control/`, `engines/`, or `production/`, and never import `runtime/` from lower planes.
- **Zero-Skip Integration Gate:** CI parses `integration-results.xml` and fails if `skipped > 0`. Keep optional heavy-model smoke tests in `scripts/smoke_test_local_models.py`, never as skipped tests inside `tests/integration/`.
- **Test-Only Synthetic Visuals:** Automated unit/integration tests that intentionally use `SyntheticVisualAdapter` MUST explicitly pass `allow_placeholder_visuals=True` to `MediaProductionPipeline(...)`. Production defaults remain fail-closed (`allow_placeholder_visuals=False`).

## 4. Reporting Integrity Rule

- Never report CI as passing unless GitHub Actions check runs for the exact HEAD SHA show `conclusion == "success"` for **both** jobs.
- Never report live visual production as complete based solely on mocked or synthetic tests; real footage acceptance requires executing `scripts/run_real_visual_acceptance.py` and visually verifying `visual_contact_sheet.png` and `final_short.mp4`.
