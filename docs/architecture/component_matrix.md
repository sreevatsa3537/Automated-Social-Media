# Component Responsibility Matrix & Authority Hierarchy

## 1. Five-Plane Responsibility Matrix

| Plane | Primary Modules | Owns | Explicitly Forbidden From |
| :--- | :--- | :--- | :--- |
| **1. Control Plane (KIOSK)** | `control/`, `web/` | Budget policies & reservations, worker registration/heartbeats, transactional DB-clock job leases & fencing tokens, HMAC-signed Publish Bundle human approvals, circuit breakers | Running `FFmpeg` renders, TTS synthesis, or unconstrained LLM loops inside web request threads |
| **2. Content Plane** | `engines/`, `contracts/` | Narrative memory (Story Bible), epistemic continuity validation, trend research/fact-checking, versioned `ProductionPackageV1` & `AssetManifestV1` contracts | Importing `production/`, `adapters/`, or calling `FFmpeg`, TTS, or publishing APIs |
| **3. Production Plane** | `production/` | Scene planning, TTS narration, `faster-whisper` word alignment, `.ass` subtitles, `-14 LUFS` audio mixing, `FFmpeg` rendering, `ffprobe` QA gate, `AssetManifestV1` emission | Importing `engines/` or branching logic on Fiction vs. Trend internals |
| **4. Data Plane** | `db/` | PostgreSQL 16 relational persistence, composite `(workspace_id, id)` FK integrity, cached DB engines, Alembic migrations, cost ledgers, audit logs | Storing generated media binaries, secrets, or mutable DB files inside Git |
| **5. External Integration Plane** | `ports/`, `adapters/` | Typed `Protocol` contracts (`ports/`) and swappable vendor adapters (`adapters/`: `S3MinioStorageAdapter`, `LocalObjectStorageAdapter`, LLMs, TTS, visuals, YouTube/Instagram APIs) | Importing `adapters/` or `db/` inside `ports/`; bypassing `BudgetPolicyEnforcer` |

*Execution Runtime Topology (`worker/`, Phase 4/10):* Worker processes execute Control-dispatched Production jobs using local hardware capabilities. In Phase 10+, remote workers talk exclusively to a Control Plane HTTP Worker API and **never** hold `DATABASE_URL`, `APPROVAL_SIGNING_KEY`, or publishing OAuth tokens.

## 2. Deterministic Authority Hierarchy
1. **KIOSK Deterministic Policies (Highest):** Budget caps, paid-inference gate, HMAC + Publish Bundle approval verification, DB-clock lease & fencing checks, and path/key guards. **No LLM output or content engine can override KIOSK.**
2. **Domain Orchestrator (`control/`, `production/`):** Advances `ProductionRun` stages strictly inside transactional Unit-of-Work sessions and granted leases.
3. **AI / Creative Generators (`engines/`, `adapters/llm/`):** Emit strictly validated Pydantic schemas only; zero shell execution or direct publishing authority.
