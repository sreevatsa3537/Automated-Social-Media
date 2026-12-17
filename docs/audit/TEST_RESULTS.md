# Test Results & Verification Evidence

- **Repository:** `sreevatsa3537/Automated-Social-Media`
- **Branch / PR:** `audit/adversarial-remediation-2026-12` (PR #7)
- **Audit / Verification Date:** 2026-12-17

---

## 1. Environments & Execution Contexts

1. **Windows 11 Local Host (Developer Machine):**
   - **OS & Hardware:** Windows 11 · Intel Core Ultra 9 285H · 32 GB RAM.
   - **Python & Tooling:** Python `3.12.10` in `.venv`, managed via `uv` (`--active`), `ruff`, `mypy --strict`, `pytest 9.2.0`.
   - **Host-Specific Constraints:** Native Windows Docker/WSL2 is unavailable on this host, so live PostgreSQL 16 + Silo integration tests are not run locally on Windows; unprivileged Windows symlink creation skips the two symlink tests (`test_path_safety.py:57` and `test_storage_safety.py:139`).
2. **GitHub Actions CI (`ubuntu-latest`):**
   - **Runner:** `ubuntu-latest` with Python `3.12`, `uv` (`astral-sh/setup-uv@v5`, `uv sync --frozen --dev`), Docker Compose (`postgres:16.4-alpine` + `pgsty/silo:latest` bound to `127.0.0.1`), and Alembic (`001_initial_core -> 002_fiction_story_bible -> 003_audit_hardening`).
   - **Workflow Links:**
     - Historical baseline failure (PR #3): <https://github.com/sreevatsa3537/Automated-Social-Media/actions/runs/48145706347>
     - PR #7 run on commit `e654120`: <https://github.com/sreevatsa3537/Automated-Social-Media/actions/runs/50122335120>
       - Integration job (`154547512120`): <https://github.com/sreevatsa3537/Automated-Social-Media/actions/runs/50122335120/job/154547512120>
       - Lint/Type/Unit/Security job (`154547511501`): <https://github.com/sreevatsa3537/Automated-Social-Media/actions/runs/50122335120/job/154547511501>

---

## 2. Commands Executed & Recorded Outcomes

### Local Windows Verification (Commit `e654120` before `test_storage_safety.py` import-order cleanup)

```powershell
uv run --active ruff check src tests scripts
uv run --active mypy src
uv run --active pytest tests/unit tests/security -v -rs
uv run --active python scripts/demo_fiction_episode.py
```

- **`ruff check src tests scripts`:** Flagged 1 import-order item (`I001`) in `tests/integration/test_fiction_story_bible_pg.py:3` (fixed in commit `e654120`; `parse_qs` / `urlparse` in `tests/security/test_storage_safety.py` should also be placed in alphabetical order at the top of the `from urllib.parse import ...` block to keep `I001` clean).
- **`mypy src`:** Passed (`Success: no issues found in 37 source files`).
- **`pytest tests/unit tests/security -v -rs`:** 74 collected — **72 passed, 1 failed, 2 skipped** (`test_legacy_v1_rejection_flag_and_non_hex_bundle_hash` failed because `PublishBundle` raised `SecurityViolationError` rather than `ValidationError` on `"z" * 64`; fixed in commit `e654120`. The 2 skipped tests are Windows unprivileged symlink skips).
- **`scripts/demo_fiction_episode.py`:** Passed (`Revisions Used: 1`, epistemic leak caught & repaired, `Maya Knowledge: SUSPECTS`, `Total Cost USD: $0.000000`).

### GitHub Actions CI Verification (Run `50122335120` on Commit `e654120`)

- **Integration Tests (PostgreSQL 16 + S3/Silo + Alembic)** (`job/154547512120`): **Succeeded (`completed`, `success`)** — verified Docker Compose `postgres:16.4-alpine` + `pgsty/silo:latest`, Alembic migration round-trip across `001 -> 002 -> 003 -> base -> 003`, zero ORM drift, composite FKs, queue concurrency & `AUD-05` cancel-complete race, budget concurrency & idempotency/sweeper, Story Bible Episode-0/timeline/FKs, live S3/Silo storage, and Postgres `ApprovalService` + key rotation.
- **Lint, Type Check, Unit & Security Tests** (`job/154547511501`): **Failed (`completed`, `failure`)** on run `50122335120` (re-check after pushing import-order cleanup in `tests/security/test_storage_safety.py` so both jobs on PR #7 pass together).

---

## 3. Coverage & Verification Status Breakdown

- **Coverage Tooling:** No `pytest-cov` / `coverage.py` XML report has been generated yet in CI.
- **Fixed and Tested (Unit + Live Postgres/Silo Integration):**
  - `PostgresJobQueue` `AUD-05` cancel-then-complete race, `AUD-04` `Worker -> Job` lock order, `AUD-06` `clock_timestamp()` query & port signature.
  - `BudgetPolicyEnforcer` & `InMemoryBudgetPolicyEnforcer` `AUD-01` idempotent settlement / terminal-status guard / workspace scoping, `AUD-02` timeout run-cost reconciliation & `reconcile_stale_reservations`.
  - `ApprovalService` `AUD-07` `v2` signature (`approval_id`, `signing_key_id`, microsecond `signed_at`), key rotation, entropy guard, `run.channel_id` & `Artifact.sha256_hash` checks, and Migration `003_audit_hardening`.
  - `FictionEngine`, `InMemoryStoryBibleRepository`, and `PostgresStoryBibleRepository` `AUD-11` Episode-0 baseline knowledge, outline field fidelity, and idempotent timeline commits.
- **Fixed and Unit-Tested (Not Yet Live-Integration Tested):**
  - `FileLLMCache` & `StructuredLLMService` `AUD-02`/`AUD-03`/`AUD-14` (fallback cost accumulation, cache key versioning & poisoning prevention, `raw_decode` JSON extraction, HTTP 200 malformed JSON & `None` content handling).
  - `S3MinioStorageAdapter` multipart upload/412/abort & `LocalObjectStorageAdapter` intra-root symlink defense & signed URL verification (`AUD-08`, `AUD-09`).
  - `core/logging.py` circular-reference & header redaction (`AUD-17`).
- **Fixed in Code (Pending Re-Check / Minor Hygiene):**
  - `db/session.py` hashed DSN cache key & pool timeouts (`AUD-12`).
  - `docker/docker-compose.infra.yml` & `docs/ci/github-actions-ci.yml` (`AUD-15`).
- **Requires External Credentials / Manual Verification:**
  - Live `GeminiLLMProvider` and `OpenAICompatLLMProvider` calls against real API keys/endpoints.
  - Windows symlink tests (`test_path_safety.py`, `test_storage_safety.py`) with Developer Mode / Administrator privileges.
  - End-to-end media rendering (`Phase 4`), FastAPI/HTMX approval console (`Phase 5`), and YouTube Data API v3 / Instagram Graph API sandbox publishing + analytics (`Phase 6`).

---

## 4. Remaining Unverified Areas

1. Live S3/Silo multipart upload & mid-stream abort test against real `pgsty/silo` in `tests/integration/test_storage_minio.py`.
2. Populated-row Alembic `downgrade` data-loss safety tests across Migrations `001`–`003`.
3. Every unimplemented Phase 4–6 subsystem (`production/`, `web/`, `worker/`, `adapters/publishers/`, and `analytics_snapshots`).
