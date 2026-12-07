# ADR-001: Five-Plane Modular Monolith Architecture

- **Status:** Accepted (Revised 2026-12-07)
- **Date:** 2026-12-06 (Revised 2026-12-07 after Phase 0/1 adversarial audit)

## Context
The platform must operate a single-laptop 3-5 Shorts/day psychological thriller pipeline immediately while preserving strict internal boundaries for multiple content engines, multi-laptop execution, and eventual multi-tenant SaaS.

## Decision
Implement a single Python 3.12 modular monolith organized into **five strict, test-enforced planes**:
1. **Control Plane (`control/`, `web/`):** KIOSK policy supervision, budget guardrails, PostgreSQL DB-clock job leases & fencing tokens, worker registry, and HMAC-signed Publish Bundle human approvals.
2. **Content Plane (`engines/`, `contracts/`):** Independent content engines (`FictionEngine`, future `TrendEngine`) emitting only the versioned, engine-agnostic `ProductionPackageV1` contract.
3. **Production Plane (`production/`):** Deterministic media assembly producing verified MP4s and `AssetManifestV1` reproducibility records.
4. **Data Plane (`db/`):** PostgreSQL 16 relational persistence with composite `(workspace_id, id)` foreign keys, `CHECK` constraints, and Alembic migrations.
5. **External Integration Plane (`ports/`, `adapters/`):** Typed `Protocol` contracts (`ports/`) and swappable vendor adapters (`adapters/`, including `S3MinioStorageAdapter`, `LocalObjectStorageAdapter`, LLM, TTS, visual, and publishing adapters).

*Execution Runtime Clarification:* Worker processes (`worker/`) are an execution runtime topology that hosts Control and Production tasks, not a 6th architectural plane.

## Consequences
- Zero microservice network overhead during Phases 1-9 while automated AST boundary tests (`tests/unit/test_architecture_boundaries.py`) prevent plane erosion.
- Extracting remote laptop workers in Phase 10 requires adding a thin Control Plane HTTP Worker API (so remote laptops never hold direct `DATABASE_URL` credentials), while keeping all Content and Production domain logic untouched.
