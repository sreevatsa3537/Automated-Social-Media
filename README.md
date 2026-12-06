# Automated Social Media — Autonomous AI Media Platform

A proprietary **Python 3.12 modular monolith** for operating original serialized short-form media pipelines (YouTube Shorts & Instagram Reels), engineered across five decoupled planes so it runs cleanly on a single Windows 11 laptop today and scales cleanly to multi-engine production, multi-laptop execution, and eventual multi-tenant SaaS.

---

## Current Project Status

| Phase | Scope | Status |
| :--- | :--- | :--- |
| **Phase 0** | Discovery, host hardware audit (`h264_qsv` verified), `CLAUDE.md`, ADRs, Mermaid diagrams, Component Matrix & Risk Register | **Complete** |
| **Phase 1** | Packaging (`uv`), strict config/logging/errors, Docker Compose Data Plane (`Postgres 16 + MinIO`), S3 adapter, SQLAlchemy 2.0 models, Alembic migration 001, `SKIP LOCKED` job queue | **Complete (Code Pushed — Install Docker Desktop locally to run DB integration tests)** |
| **Phase 2** | `LLMProviderPort`, `BudgetPolicyEnforcer`, structured output repair loop, model benchmark harness | Next |
| **Phase 3** | Fiction Engine — Relational Story Bible, character epistemic states, 10-episode thriller arc & continuity validator | Planned |
| **Phase 4** | Deterministic Media Pipeline (`Kokoro-82M` / `Piper`, `faster-whisper`, `.ass` subtitles, `-14 LUFS` mix, `FFmpeg`, `ffprobe` QA) | Planned |
| **Phase 5–6** | FastAPI + HTMX Human Approval Console (`SHA-256` hash lock) + Official YouTube/Instagram Publishers & Analytics | Planned |
| **Phase 7–13** | 3–5 Shorts/day stabilization → Retention loop → Trend Engine → Multi-laptop fleet → KIOSK hardening → SaaS → Cloud HA | Gate-Controlled |

---

## Verified Development Host Baseline

Audited via `python scripts/verify_host_env.py`:
- **OS & Hardware:** Windows 11 · Intel Core Ultra 9 285H · Integrated Intel Arc GPU · 31.5 GiB RAM · 568+ GiB free disk
- **Python Environment:** Python `3.12.10` in local `.venv`, managed via `uv`
- **Media Acceleration:** `FFmpeg` + `ffprobe` with all 7 required filters (`zoompan`, `xfade`, `sidechaincompress`, `loudnorm`, `ass`, `blackdetect`, `silencedetect`) and **live `h264_qsv` hardware encoding verified**
- **Local Backing Services:** Docker Desktop running **PostgreSQL 16** + **MinIO (S3-compatible)** via `docker/docker-compose.infra.yml`

---

## Five-Plane Architecture

1. **Control Plane (`src/media_platform/control/`, `web/`):** KIOSK policy supervision, hard budget enforcement (`ALLOW_PAID_INFERENCE=false` default), job leases with monotonic fencing tokens, worker registry, and cryptographic (`SHA-256`) human approval locks.
2. **Content Plane (`src/media_platform/engines/`):** Pluggable `FictionEngine` (relational Story Bible + character knowledge states) and future `TrendEngine`, emitting only an engine-agnostic `ProductionPackage` contract.
3. **Production Plane (`src/media_platform/production/`):** Shared deterministic pipeline (ScenePlanner, `Kokoro`/`Piper` TTS, `faster-whisper` word alignment, mobile-safe `.ass` subtitles, two-pass `-14 LUFS` sidechain audio mix, `FFmpeg` 2.5D renderer, `ffprobe` QA gate).
4. **Data Plane (`src/media_platform/db/`, `adapters/storage/`):** PostgreSQL 16 (system of record + transactional job queue) and S3-compatible MinIO/R2 (content-addressed artifacts). Git never stores media, secrets, or local DBs.
5. **External Integration Plane (`src/media_platform/ports/`, `adapters/`):** Protocol interfaces decoupling LLM, TTS, Visual, Storage, and YouTube/Instagram adapters from business logic.

See [`docs/architecture/system_diagrams.md`](docs/architecture/system_diagrams.md), [`docs/architecture/component_matrix.md`](docs/architecture/component_matrix.md), [`docs/architecture/risk_register.md`](docs/architecture/risk_register.md), and `docs/architecture/ADR-*.md` for full design records.

---

## Gate-Driven Execution Workflow

```mermaid
flowchart TD
    classDef active fill:#dcfce7,stroke:#15803d,stroke-width:2px,color:#0f172a
    classDef gate fill:#fef9c3,stroke:#a16207,stroke-width:2px,color:#0f172a
    classDef stage2 fill:#e0f2fe,stroke:#0369a1,stroke-width:1.5px,color:#0f172a
    classDef stage3 fill:#e0e7ff,stroke:#4338ca,stroke-width:1.5px,color:#0f172a
    classDef stage4 fill:#f3e8ff,stroke:#7e22ce,stroke-width:1.5px,color:#0f172a

    subgraph STAGE1["STAGE 1: Single-Laptop MVP (Phases 0–6)"]
        S1_INFRA[("Postgres 16 + MinIO<br/>(Native Win11 Python .venv)")]:::active
        S1_CORE["Phases 1–2: Config, Budget Guard,<br/>LLM Port, Postgres SKIP LOCKED Queue"]:::active
        S1_FICTION["Phase 3: Story Bible & Continuity Engine"]:::active
        S1_MEDIA["Phase 4: Kokoro/Whisper/.ass/-14 LUFS/FFmpeg + QA"]:::active
        S1_HTMX["Phase 5–6: HTMX SHA-256 Approval + YT/IG Publishers"]:::active
        S1_INFRA --> S1_CORE --> S1_FICTION --> S1_MEDIA --> S1_HTMX
    end

    G1{"GATE 1: 14d @ 3-5/day<br/>Approval >= 70%"}:::gate
    S2["STAGE 2 (Phases 7–8): Daily Ops KPIs & Retention Feedback Loop"]:::stage2
    G2{"GATE 2: Traction Proven &<br/>Render > 90 min/day"}:::gate
    S3["STAGE 3 (Phases 9–10): Trend Engine + Multi-Laptop Fleet"]:::stage3
    G3{"GATE 3: 3+ Paying Pilots"}:::gate
    S4["STAGE 4 (Phases 11–13): KIOSK Hardening, SaaS RLS & Scale"]:::stage4

    S1_HTMX ==> G1
    G1 -.->|Revise hooks/pipeline| S1_FICTION
    G1 ==>|Passed| S2
    S2 ==> G2
    G2 -.->|Stay on 1 laptop| S2
    G2 ==>|Passed| S3
    S3 ==> G3
    G3 -.->|Internal channels only| S3
    G3 ==>|Passed| S4
```

---

## Quickstart (Windows 11 PowerShell — Existing `.venv`)

```powershell
# 1. Pull latest branch updates
git pull origin feat/phase0-phase1-foundation

# 2. Run non-destructive Phase 0 host & FFmpeg QSV audit
python scripts/verify_host_env.py

# 3. Sync dependencies into your active .venv without creating a duplicate venv
uv sync --active

# 4. Run quality gates (zero network or Docker required)
uv run --active ruff check src tests scripts
uv run --active mypy src
uv run --active pytest tests/unit

# 5. Once Docker Desktop is installed and running: start Postgres 16 + MinIO & apply migrations
.\scripts\bootstrap.ps1
uv run --active alembic upgrade head

# 6. Run live PostgreSQL concurrency & lease-fencing integration tests
$env:RUN_INTEGRATION_TESTS="1"
uv run --active pytest tests/integration
```

## Quickstart (Linux Bash)

```bash
python3 scripts/verify_host_env.py
./scripts/bootstrap.sh
uv run alembic upgrade head
uv run pytest tests/unit
```
