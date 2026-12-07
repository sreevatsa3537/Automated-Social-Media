# System Architecture & Phased Execution Diagrams

Paste either Mermaid code block directly into [mermaid.ai](https://mermaid.ai) or [mermaid.live](https://mermaid.live), or view natively on GitHub.

---

## 1. Original Baseline Architecture (Historical Audited Blueprint)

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

    subgraph CONTROL["Control Plane - KIOSK (Rust)"]
        KIOSK_RUST["Rust Supervisory Controller"]:::control
        KIOSK_BUDGET["Budget Enforcement & Security Controls"]:::control
        KIOSK_PUB["Publishing Verification & Admin Gate"]:::control
    end

    subgraph ORCH["Core App & Dual Orchestration"]
        CORE_PY["Python 3.12 Modular Monolith"]:::orch
        LANGGRAPH["LangGraph"]:::orch
        N8N["n8n"]:::orch
        WORKERS["Python Background Workers"]:::orch
    end

    subgraph ENGINES["Content Engines"]
        FICTION["Fiction Engine"]:::engine
        TREND["Trend Engine"]:::engine
    end

    subgraph PRODUCTION["Shared Production Engine & Media Stack"]
        PROD_SCENE["Scene Planning"]:::media
        PROD_VIS["ComfyUI + External APIs + Pillow + Blender"]:::media
        PROD_TTS["TTS + Subtitles + Sound Design"]:::media
        PROD_RENDER["FFmpeg Video Rendering"]:::media
    end

    subgraph DATA["Data Plane"]
        DB_PG[("PostgreSQL")]:::data
        DB_SQLITE[("SQLite Dev DB")]:::data
        REDIS_Q[("Redis + Task Queues")]:::data
        S3_STORE[("S3 Storage")]:::data
    end

    UI_REACT <--> UI_PWA
    UI_REACT --> UI_AUTH --> KIOSK_RUST
    KIOSK_RUST --> KIOSK_BUDGET --> CORE_PY
    KIOSK_RUST --> KIOSK_PUB
    CORE_PY --> LANGGRAPH --> FICTION --> PROD_SCENE
    CORE_PY --> N8N --> WORKERS <--> REDIS_Q
    LANGGRAPH --> TREND --> PROD_SCENE
    PROD_SCENE --> PROD_VIS --> PROD_RENDER --> S3_STORE
    PROD_SCENE --> PROD_TTS --> PROD_RENDER
    CORE_PY <--> DB_PG
    CORE_PY -.->|Dev Mode| DB_SQLITE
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

    subgraph STAGE1["STAGE 1: Single-Laptop MVP (Phases 0-6 - Active)"]
        direction TB
        S1_INFRA[("Data Plane:<br/>PostgreSQL 16 (127.0.0.1 Docker or Native)<br/>+ MinIO S3 or LocalObjectStorageAdapter")]:::active
        S1_CORE["Phases 1-2 Core:<br/>Hardened Config, Recursive Log Redaction,<br/>Composite-FK Schema, DB-Clock SKIP LOCKED Queue,<br/>Two-Phase Budget Enforcer & LLM Port"]:::active
        S1_FICTION["Phase 3 Fiction Engine:<br/>Relational Story Bible + Epistemic Validator<br/>-> Versioned ProductionPackageV1"]:::active
        S1_MEDIA["Phase 4 Deterministic Media Pipeline:<br/>Kokoro/Piper TTS -> faster-whisper -> .ass Subtitles<br/>-> -14 LUFS Mix -> Pillow 9:16 -> FFmpeg h264_qsv"]:::active
        S1_QA["Automated QA Gate:<br/>ffprobe, Sync Delta, Black/Silence Detect,<br/>AssetManifestV1 Reproducibility Record"]:::active
        S1_HTMX["Phase 5 Human Approval UI:<br/>FastAPI + Jinja2 + HTMX Console<br/>(MP4 + PublishBundle SHA-256 + Control Plane HMAC)"]:::active
        S1_PUB["Phase 6 Official Publishers:<br/>YouTube Data API v3 + IG Graph API<br/>(Sandbox First + Resumable Idempotency)"]:::active

        S1_INFRA --> S1_CORE --> S1_FICTION --> S1_MEDIA --> S1_QA --> S1_HTMX --> S1_PUB
    end

    G1{"GATE 1:<br/>14 Days at 3-5 Shorts/Day?<br/>First-Pass Approval >= 70%<br/>& N >= 30 Videos?"}:::gate

    subgraph STAGE2["STAGE 2: Daily Ops & Retention Loop (Phases 7-8)"]
        direction TB
        S2_BATCH["Phase 7 Daily Operation:<br/>Staged Batch Scheduler, Asset Reuse Cache,<br/>Scratch & S3 GC & 9 Production KPIs"]:::stage2
        S2_LOOP["Phase 8 Quality Intelligence:<br/>3s Hook vs. Body Retention Diagnostics<br/>-> Human-Gated Editorial Playbook Updates"]:::stage2

        S2_BATCH --> S2_LOOP
    end

    G2{"GATE 2:<br/>Primary Channel Traction Proven<br/>& Single-Laptop Render > 90 min/day?"}:::gate

    subgraph STAGE3["STAGE 3: Multi-Engine & Multi-Laptop Fleet (Phases 9-10)"]
        direction TB
        S3_TREND["Phase 9 Multi-Engine & Channels:<br/>Add Trend Engine (Sanitized Sources + Citations)<br/>& Isolated Per-Channel Configs/Credentials"]:::stage3
        S3_FLEET["Phase 10 Distributed Execution:<br/>Control Plane HTTP Worker API over PostgreSQL 16<br/>(No Direct DB or OAuth Creds on Remote Laptops)"]:::stage3
        S3_FENCE["Fleet Safety:<br/>Protocol Versioning, Disk Admission Guards,<br/>Revocable Worker Tokens & Fencing Tokens"]:::stage3

        S3_TREND --> S3_FLEET --> S3_FENCE
    end

    G3{"GATE 3:<br/>3+ External Paying Pilots<br/>& Fleet > 3 Machines?"}:::gate

    subgraph STAGE4["STAGE 4: KIOSK Hardening, SaaS & Scale (Phases 11-13)"]
        direction TB
        S4_KIOSK["Phase 11 KIOSK Observability:<br/>Circuit Breakers, Prometheus + Grafana<br/>(Redis/Rust ONLY if Measured Bottleneck)"]:::stage4
        S4_SAAS["Phase 12 Multi-Tenant SaaS:<br/>PostgreSQL FORCE RLS + Non-Owner Role,<br/>KMS Vault, Billing & React/TS Portal"]:::stage4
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
