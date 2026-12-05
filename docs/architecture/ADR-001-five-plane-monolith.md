# ADR-001: Five-Plane Modular Monolith Architecture

- **Status:** Accepted
- **Date:** 2026-12-06

## Context
The platform must operate a single-laptop 3–5 Shorts/day psychological thriller pipeline immediately while preserving a clean path to multiple content engines, multi-laptop execution, and eventual multi-tenant SaaS.

## Decision
Implement a single Python 3.12 modular monolith organized into five strict planes:
1. **Control Plane (`control/`, `web/`):** KIOSK policy supervision, budget guardrails, job leases, worker registry, and cryptographic (`SHA-256`) human approvals.
2. **Content Plane (`engines/`):** Independent content engines (`FictionEngine`, future `TrendEngine`) emitting an engine-agnostic `ProductionPackage` contract.
3. **Production Plane (`production/`):** Deterministic media assembly (`Kokoro`/`Piper` TTS, `faster-whisper`, `.ass` subtitles, `-14 LUFS` audio mix, `FFmpeg` render, `ffprobe` QA).
4. **Data Plane (`db/`, `adapters/storage/`):** PostgreSQL 16 + S3-compatible object storage (MinIO locally, R2/S3 in cloud).
5. **External Integration Plane (`ports/`, `adapters/`):** Protocol interfaces decoupling vendor APIs from business logic.

## Consequences
- Zero microservice serialization or network overhead during Phases 1–9.
- Any plane or adapter can be extracted into separate worker processes or cloud services in Phases 10–13 without rewriting domain logic.
