# ADR-003: Defer Premature Infrastructure and Permanently Remove n8n

- **Status:** Accepted
- **Date:** 2026-12-06

## Decision
1. **Permanently remove:** `n8n` (causes split-brain workflow state and credential duplication), `SQLite`, `Blender`, `MoviePy`, and offline `IndexedDB/Service Worker` PWA caching.
2. **Defer behind measurable phase gates:**
   - **Redis + Dramatiq:** Deferred until Phase 10 (multi-laptop execution).
   - **Rust KIOSK binary, LangGraph, Prometheus, Grafana:** Deferred until Phase 11 (fleet operations).
   - **React + TypeScript SPA:** Deferred until Phase 12 (external multi-tenant SaaS); use FastAPI + Jinja2 + HTMX in Phase 5.
   - **Kubernetes:** Deferred until Phase 13 (greater than 10 cloud worker nodes or 50 paying tenants).

## Consequences
Compresses time to the first human-approved Short from months to weeks while retaining every interface boundary needed for later scale.
