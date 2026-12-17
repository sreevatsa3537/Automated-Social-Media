# Component Responsibility Matrix & Authority Hierarchy

*Last updated: 2026-12-17 (Phases 0-3 implemented).*

## 1. Five-Plane Responsibility Matrix

| Plane | Primary Modules | Owns | Explicitly Forbidden From |
| :--- | :--- | :--- | :--- |
| **1. Control Plane (KIOSK)** | `control/` (`budget.py`, `job_queue.py`, `approvals.py`), `web/` | Two-phase budget policies & PostgreSQL reservations, worker registration/heartbeats, transactional `clock_timestamp()` job leases & fencing tokens, HMAC-signed Publish Bundle human approvals, circuit breakers | Importing `adapters/`, `engines/`, or `production/`; running `FFmpeg` renders, TTS synthesis, or unconstrained LLM loops inside web threads |
| **2. Content Plane** | `engines/` (`engines/fiction/`), `contracts/` (`ProductionPackageV1`, `AssetManifestV1`) | Relational Story Bible state & repositories, Stage 1 deterministic epistemic continuity validator + optional Stage 2 LLM critic, trend research/fact-checking (Phase 9), emitting versioned `ProductionPackageV1` | Importing `production/` or `adapters/`; calling `FFmpeg`, TTS, or publishing APIs |
| **3. Production Plane** | `production/` (Phase 4) | Scene planning, TTS narration, `faster-whisper` word alignment, `.ass` subtitles, `-14 LUFS` audio mixing, `FFmpeg` rendering, `ffprobe` QA gate, `AssetManifestV1` emission | Importing `engines/` or `adapters/`; branching logic on Fiction vs. Trend internals |
| **4. Data Plane** | `db/` (`session.py`, `models/core.py`, `models/fiction.py`, `migrations/` `001`-`002`) | PostgreSQL 16 relational persistence across 15 core + Story Bible tables, composite `(workspace_id, ...)` FK integrity, cached DB engines, Alembic migrations, cost ledgers, audit logs | Importing `adapters/`, `control/`, `engines/`, or `production/`; storing generated media binaries, secrets, or mutable DB files inside Git |
| **5. External Integration Plane** | `ports/` (`llm.py`, `queue.py`, `storage.py`), `adapters/` (`adapters/llm/`, `adapters/storage/`), `config/model_profiles.yaml` | Typed `Protocol` contracts (`ports/`) and swappable vendor adapters (`GeminiLLMProvider`, `OpenAICompatLLMProvider`, `DeterministicMockLLMProvider`, `StructuredLLMService`, `FileLLMCache`, `S3MinioStorageAdapter`, `LocalObjectStorageAdapter`, future TTS/visual/publisher adapters) | Importing `adapters/` or `db/` inside `ports/`; importing `control/`, `db/`, `engines/`, or `production/` inside `adapters/`; bypassing `BudgetEnforcerPort` |

*Execution Runtime Topology (`worker/`, Phase 4/10):* Worker processes execute Control-dispatched Production jobs using local hardware capabilities. In Phase 10+, remote workers talk exclusively to a Control Plane HTTP Worker API and **never** hold `DATABASE_URL`, `APPROVAL_SIGNING_KEY`, or publishing OAuth tokens.

*Automated Enforcement:* Both absolute and relative cross-plane imports are verified on every commit by `tests/unit/test_architecture_boundaries.py`.

## 2. Deterministic Authority Hierarchy
1. **KIOSK Deterministic Policies (Highest):** Budget caps & two-phase reservations, paid-inference gate, HMAC + Publish Bundle approval verification, DB-clock lease & fencing checks, and path/key guards. **No LLM output or content engine can override KIOSK.**
2. **Domain Orchestrator (`control/`, `engines/`, `production/`):** Advances `ProductionRun` and Story Bible state strictly inside transactional Unit-of-Work sessions, deterministic validation gates, and granted leases.
3. **AI / Creative Generators (`adapters/llm/`):** Emit strictly validated Pydantic schemas under `BudgetEnforcerPort` only; zero shell execution, zero direct DB mutations, and zero publishing authority.
