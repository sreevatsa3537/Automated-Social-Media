# Automated Social Media — Autonomous AI Media Platform

A proprietary Python 3.12 modular monolith for operating original serialized short-form media pipelines (YouTube Shorts & Instagram Reels), engineered across five decoupled planes:

- **Control Plane:** KIOSK policy supervisor, budget enforcement (`ALLOW_PAID_INFERENCE=false` by default), job leases/fencing tokens, and cryptographic (`SHA-256`) human approval locks.
- **Content Plane:** Relational Story Bible & epistemic continuity engine (Fiction Engine) and future Trend Engine, emitting an engine-agnostic `ProductionPackage`.
- **Production Plane:** Deterministic local-first media pipeline (`Kokoro-82M` / `Piper` TTS, `faster-whisper` word alignment, `.ass` subtitles, two-pass `-14 LUFS` sidechain audio mixing, `FFmpeg` 2.5D rendering, and `ffprobe` QA gate).
- **Data Plane:** PostgreSQL 16 (system of record + transactional job queue) and S3-compatible MinIO/R2 (content-addressed artifacts).
- **External Integration Plane:** Protocol-abstracted adapters for LLMs, TTS, visual generation, storage, and official YouTube/Instagram APIs.

## Quickstart (Windows 11 PowerShell)

```powershell
# 1. Run non-destructive Phase 0 host & FFmpeg QSV audit
python scripts/verify_host_env.py

# 2. Bootstrap local environment, Postgres 16, and MinIO
.\scripts\bootstrap.ps1

# 3. Run checks and unit tests
uv run ruff check src tests scripts
uv run mypy src
uv run pytest
```

## Quickstart (Linux Bash)

```bash
python3 scripts/verify_host_env.py
./scripts/bootstrap.sh
uv run pytest
```
