# ADR-003: Permanently Remove Split-Brain Tools and Defer Heavy Infra Behind Measured Gates

- **Status:** Accepted (Revised 2026-12-07)
- **Date:** 2026-12-06 (Revised 2026-12-07 after Phase 0/1 adversarial audit)

## Decision
1. **Permanently remove:** `n8n` (causes split-brain workflow state and credential duplication), `SQLite`, `Blender`, `MoviePy`, and offline `IndexedDB/Service Worker` PWA caching.
2. **Gate behind concrete operational milestones:**
   - **Control Plane HTTP Worker API (Phase 10):** Replaces direct Postgres access for remote laptops so remote machines never hold DB or publishing credentials.
   - **Observability Stack (`Prometheus` + `Grafana`):** Deferred until Phase 11 fleet operations.
   - **React + TypeScript SPA & PostgreSQL `FORCE ROW LEVEL SECURITY`:** Deferred until Phase 12 external multi-tenant SaaS; use FastAPI + Jinja2 + HTMX in Phase 5.
   - **Kubernetes:** Deferred until Phase 13 (>10 cloud worker nodes or >50 paying tenants).
3. **Remove as automatic phase mandates (conditional on measured bottlenecks only):**
   - **Redis / Dramatiq:** For 3-500 Shorts/day with long-running (30s-300s) media jobs, PostgreSQL `FOR UPDATE SKIP LOCKED` behind the Control Plane HTTP Worker API avoids dual-state sync. Adopt Redis only if measured Postgres polling contention exceeds thresholds (>50 short jobs/sec).
   - **Rust KIOSK Binary:** Adopt only if measured CPU/memory profiling proves Python control-plane supervision cannot meet latency targets.

## Consequences
Compresses time to the first human-approved Short from months to weeks while avoiding unnecessary second languages and dual-state message brokers.
