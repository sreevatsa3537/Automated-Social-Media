# Component Responsibility Matrix & Authority Hierarchy

## 1. Five-Plane Responsibility Matrix

| Plane | Primary Modules | Owns | Explicitly Forbidden From |
| :--- | :--- | :--- | :--- |
| **Control Plane (KIOSK)** | `control/`, `web/` | Budget policies, worker registration/heartbeats, transactional job leases & fencing tokens, cryptographic `SHA-256` human approval records, circuit breakers | Running `FFmpeg` renders, TTS synthesis, or raw unconstrained LLM loops inside web threads |
| **Execution Plane** | `worker/` | Hardware capability probing, claiming capability-matched job leases, heartbeating, uploading staged artifacts, cleaning local scratch | Holding master YouTube/Instagram OAuth tokens or modifying budget/approval policies |
| **Data Plane** | `db/`, `adapters/storage/` | PostgreSQL 16 relational persistence, Story Bible state, cost ledgers, audit logs, MinIO/S3 content-addressed binary artifacts | Storing generated binaries, secrets, or mutable DB files inside Git |
| **Content Plane** | `engines/fiction/`, `engines/trend/`, `contracts/` | Narrative memory, epistemic state validation, trend discovery/fact-checking, emitting engine-agnostic `ProductionPackage` contracts | Calling `FFmpeg`, `Pillow`, TTS engines, or publishing APIs directly |
| **Production Plane** | `production/` | Scene planning, TTS narration orchestration, `faster-whisper` word alignment, `.ass` subtitles, `-14 LUFS` audio mixing, `FFmpeg` rendering, `ffprobe` QA gate | Branching behavior based on Fiction vs. Trend engine internals |
| **External Integration Plane** | `ports/`, `adapters/` | Typed `Protocol` contracts & swappable vendor adapters (LLMs, TTS, Visuals, Storage, YouTube Data API v3, Instagram Graph API) | Bypassing `BudgetPolicyEnforcer` or leaking vendor SDK types into domain modules |

## 2. Deterministic Authority Hierarchy
1. **KIOSK Deterministic Policies (Highest):** Budget caps, paid-inference gate, cryptographic approval hash locks, fencing token checks, and path-traversal guards. **No LLM output or content engine can override KIOSK.**
2. **Domain Orchestrator (`control/`, `production/`):** Advances `ProductionRun` stages strictly within KIOSK's granted leases and budget envelope.
3. **AI / Creative Generators (`engines/`, `adapters/llm/`):** Emit strictly validated Pydantic schemas only; zero shell execution or direct publishing authority.
