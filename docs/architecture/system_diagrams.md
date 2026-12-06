# System Architecture & Phased Execution Diagrams

Paste either Mermaid code block directly into [mermaid.ai](https://mermaid.ai) or [mermaid.live](https://mermaid.live), or view natively on GitHub.

---

## 1. Original Baseline Architecture (Audited Blueprint)

```mermaid
flowchart TD
    classDef control fill:#fee2e2,stroke:#b91c1c,stroke-width:2px,color:#0f172a
    classDef ui fill:#e0e7ff,stroke:#4338ca,stroke-width:1.5px,color:#0f172a
    classDef orch fill:#fef3c7,stroke:#b45309,stroke-width:1.5px,color:#0f172a
    classDef engine fill:#dcfce7,stroke:#15803d,stroke-width:1.5px,color:#0f172a
    classDef media fill:#f3e8ff,stroke:#7e22ce,stroke-width:1.5px,color:#0f172a
    classDef data fill:#e0f2fe,stroke:#0369a1,stroke-width:1.5px,color:#0f172a
    classDef infra fill:#f1f5f9,stroke:#475569,stroke-width:1.5px,color:#0f172a

    subgraph FRONTEND["Frontend & Admin (Mobile-First PWA)"]
        UI_REACT["React + TypeScript + Tailwind + Zustand"]:::ui
        UI_PWA["Service Worker + IndexedDB<br/>(Offline Dashboard Access)"]:::ui
        UI_AUTH["Secure Auth & Review Controls"]:::ui
    end

    subgraph CONTROL["Control Plane — KIOSK (Rust)"]
        KIOSK_RUST["Rust Supervisory Controller<br/>(Worker Health, Crash Recovery, Alerts)"]:::control
        KIOSK_BUDGET["Budget Enforcement, Provider Monitor<br/>& Security Controls"]:::control
        KIOSK_PUB["Publishing Verification<br/>& Admin Gate"]:::control
    end

    subgraph ORCH["Core App & Dual Orchestration"]
        CORE_PY["Python 3.12 Modular Monolith<br/>(Provider Abstraction, State Machines, Events)"]:::orch
        LANGGRAPH["LangGraph<br/>(Stateful AI Workflows)"]:::orch
        N8N["n8n<br/>(External Integrations & Scheduling)"]:::orch
        WORKERS["Python Background Workers"]:::orch
    end

    subgraph ENGINES["Content Engines"]
        FICTION["Fiction Engine<br/>(Story Bible, Characters, Timeline,<br/>Knowledge-State, Continuity)"]:::engine
        TREND["Trend Engine<br/>(Topic Discovery, Research,<br/>Fact-Check, Scoring, Packaging)"]:::engine
    end

    subgraph PRODUCTION["Shared Production Engine & Media Stack"]
        PROD_SCENE["Scene Planning & Character Consistency"]:::media
        PROD_VIS["Visual Generation<br/>(ComfyUI + External APIs + Pillow + Blender)"]:::media
        PROD_TTS["Narration & Audio<br/>(Local/External TTS, Subtitles, Sound Design)"]:::media
        PROD_RENDER["FFmpeg Video Rendering<br/>& Quality Validation"]:::media
    end

    subgraph DATA["Data Plane"]
        DB_PG[("PostgreSQL<br/>(Central Production DB)")]:::data
        DB_SQLITE[("SQLite<br/>(Local Dev DB)")]:::data
        REDIS_Q[("Redis + Task Queues")]:::data
        S3_STORE[("S3-Compatible<br/>Media Storage")]:::data
    end

    subgraph PUBLISH["Publishing & Analytics"]
        PUB_YT["YouTube Publishing<br/>& Scheduling"]:::engine
        PUB_IG["Instagram Publishing<br/>& Scheduling"]:::engine
        ANALYTICS["Audience & Retention Analytics<br/>(Feedback-Driven Loop)"]:::engine
    end

    subgraph INFRA["Observability, Multi-Machine & Scale"]
        DOCKER["Docker & Docker Compose"]:::infra
        OBS_STACK["Prometheus + Grafana<br/>+ Structured Logging"]:::infra
        MULTI_NODE["Multi-Laptop git clone Bootstrap<br/>+ Hybrid Cloud Workers"]:::infra
        K8S["Kubernetes Cluster<br/>(Future Multi-Tenant SaaS)"]:::infra
    end

    UI_REACT <--> UI_PWA
    UI_REACT --> UI_AUTH --> KIOSK_RUST
    KIOSK_RUST --> KIOSK_BUDGET --> CORE_PY
    KIOSK_RUST --> KIOSK_PUB

    CORE_PY --> LANGGRAPH
    CORE_PY --> N8N
    LANGGRAPH --> FICTION
    LANGGRAPH --> TREND
    N8N --> WORKERS
    WORKERS <--> REDIS_Q

    FICTION --> PROD_SCENE
    TREND --> PROD_SCENE
    PROD_SCENE --> PROD_VIS
    PROD_SCENE --> PROD_TTS
    PROD_VIS --> PROD_RENDER
    PROD_TTS --> PROD_RENDER

    PROD_RENDER --> S3_STORE
    CORE_PY <--> DB_PG
    CORE_PY -.->|Dev Mode| DB_SQLITE
    FICTION <--> DB_PG

    PROD_RENDER --> KIOSK_PUB
    KIOSK_PUB --> PUB_YT
    KIOSK_PUB --> PUB_IG
    PUB_YT --> ANALYTICS
    PUB_IG --> ANALYTICS
    ANALYTICS -.->|Improve Future Content| FICTION
    ANALYTICS -.->|Improve Future Content| TREND

    WORKERS -.-> MULTI_NODE
    MULTI_NODE -.-> DOCKER
    DOCKER -.-> K8S
    KIOSK_RUST -.-> OBS_STACK
```

---

## 2. Revised Gate-Driven Phased Workflow (Active Implementation Plan)

```mermaid
flowchart TD
    classDef active fill:#dcfce7,stroke:#15803d,stroke-width:2px,color:#0f172a
    classDef gate fill:#fef9c3,stroke:#a16207,stroke-width:2px,color:#0f172a
    classDef stage2 fill:#e0f2fe,stroke:#0369a1,stroke-width:1.5px,color:#0f172a
    classDef stage3 fill:#e0e7ff,stroke:#4338ca,stroke-width:1.5px,color:#0f172a
    classDef stage4 fill:#f3e8ff,stroke:#7e22ce,stroke-width:1.5px,color:#0f172a
    classDef cut fill:#fee2e2,stroke:#b91c1c,stroke-width:1.5px,stroke-dasharray: 5 5,color:#0f172a

    subgraph STAGE1["STAGE 1: Single-Laptop MVP (Phases 0–6 — Build Now)"]
        direction TB
        S1_INFRA[("Docker Compose Infra:<br/>PostgreSQL 16 + MinIO S3<br/>(Native Win11 Python 3.12 .venv)")]:::active
        S1_CORE["Phase 1–2 Core:<br/>Config, Budget Guard (Paid=False),<br/>LLM Port, Postgres SKIP LOCKED Queue"]:::active
        S1_FICTION["Phase 3 Fiction Engine:<br/>Relational Story Bible + Epistemic<br/>Continuity Validator → ProductionPackage"]:::active
        S1_MEDIA["Phase 4 Deterministic Media Pipeline:<br/>Kokoro/Piper TTS → faster-whisper Sync → .ass Subtitles<br/>→ -14 LUFS Mix → Pillow 9:16 → FFmpeg h264_qsv"]:::active
        S1_QA["Automated QA Gate:<br/>ffprobe, Sync Delta, Black/Silence Detect,<br/>Asset Provenance Manifest"]:::active
        S1_HTMX["Phase 5 Human Approval UI:<br/>FastAPI + Jinja2 + HTMX Console<br/>(Cryptographic SHA-256 Lock)"]:::active
        S1_PUB["Phase 6 Official Publishers:<br/>YouTube Data API v3 + IG Graph API<br/>(Sandbox First + Analytics Snapshots)"]:::active

        S1_INFRA --> S1_CORE --> S1_FICTION --> S1_MEDIA --> S1_QA --> S1_HTMX --> S1_PUB
    end

    G1{"GATE 1:<br/>14 Days at 3–5 Shorts/Day?<br/>First-Pass Approval >= 70%<br/>& N >= 30 Videos?"}:::gate

    subgraph STAGE2["STAGE 2: Daily Ops & Retention Loop (Phases 7–8)"]
        direction TB
        S2_BATCH["Phase 7 Daily Operation:<br/>Staged Batch Scheduler, Asset Reuse Cache,<br/>Scratch Disk GC & 9 Production KPIs"]:::stage2
        S2_LOOP["Phase 8 Quality Intelligence:<br/>3s Hook vs. Body Retention Diagnostics<br/>→ Human-Gated Editorial Playbook Updates"]:::stage2

        S2_BATCH --> S2_LOOP
    end

    G2{"GATE 2:<br/>Primary Channel Traction Proven<br/>& Single-Laptop Render > 90 min/day?"}:::gate

    subgraph STAGE3["STAGE 3: Multi-Engine & Multi-Laptop Fleet (Phases 9–10)"]
        direction TB
        S3_TREND["Phase 9 Multi-Engine & Channels:<br/>Add Trend Engine (Sanitized Sources + Citations)<br/>& Isolated Per-Channel Configs/Credentials"]:::stage3
        S3_FLEET["Phase 10 Distributed Execution:<br/>Always-On Central Host + Redis/Dramatiq<br/>+ One-Command join_worker Bootstrap"]:::stage3
        S3_FENCE["Concurrency Safety:<br/>Hardware Capability Probe, Heartbeats<br/>& Monotonic Fencing Tokens"]:::stage3

        S3_TREND --> S3_FLEET --> S3_FENCE
    end

    G3{"GATE 3:<br/>3+ External Paying Pilots<br/>& Fleet > 3 Machines?"}:::gate

    subgraph STAGE4["STAGE 4: KIOSK Hardening, SaaS & Scale (Phases 11–13)"]
        direction TB
        S4_KIOSK["Phase 11 KIOSK Control Plane:<br/>Circuit Breakers, Worker Privilege Split,<br/>Prometheus + Grafana (Rust/LangGraph Optional)"]:::stage4
        S4_SAAS["Phase 12 Multi-Tenant SaaS:<br/>PostgreSQL Row-Level Security (RLS),<br/>KMS Vault, Billing & React/TS Customer Portal"]:::stage4
        S4_K8S["Phase 13 Cloud HA & Scale:<br/>Managed Postgres + Cloudflare R2<br/>(Kubernetes ONLY at 10+ Nodes / 50+ Tenants)"]:::stage4

        S4_KIOSK --> S4_SAAS --> S4_K8S
    end

    subgraph REMOVED["Permanently Cut (Avoided Split-Brain & Bloat)"]
        CUT_LIST["REMOVED:<br/>• n8n (Dual workflow split-brain)<br/>• SQLite (Postgres dialect/lock drift)<br/>• Blender & MoviePy (Throughput killers)<br/>• Offline IndexedDB / Service Worker PWA"]:::cut
    end

    S1_PUB ==> G1
    G1 -.->|Revise hooks, pacing, or pipeline| S1_FICTION
    G1 ==>|Passed| S2_BATCH
    S2_LOOP ==> G2
    G2 -.->|Stay on 1 laptop & optimize| S2_BATCH
    G2 ==>|Passed| S3_TREND
    S3_FENCE ==> G3
    G3 -.->|Operate internal channels only| S3_FLEET
    G3 ==>|Passed| S4_KIOSK
```
