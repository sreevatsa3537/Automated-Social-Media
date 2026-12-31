---
name: automated-pipeline-ops
description: End-to-end operational automation runbook for running Postgres 16 + S3/Silo, configuring real visual & VoiceStudio TTS providers, running AutonomousFilmOrchestrator, operating MediaRenderWorker with checkpoints & Gemini Visual QA, managing Admin ProviderPolicy, and running ArtifactGarbageCollector. Load when executing or automating media production runs.
---

# Automated Pipeline Operations Runbook

Use this skill to execute, configure, or troubleshoot automated media generation end-to-end on Windows 11 (PowerShell) or Linux.

## 1. Environment & Data Plane Bootstrap

1. **Audit Host Capabilities (FFmpeg, `h264_qsv`, Python 3.12, Docker):**
   ```powershell
   python scripts/verify_host_env.py --allow-no-docker
   uv sync --frozen --dev --active
   ```
2. **Start Localhost Data Plane (PostgreSQL 16.4 + Silo S3 on `127.0.0.1`):**
   ```powershell
   .\scripts\bootstrap.ps1          # Linux/macOS: bash scripts/bootstrap.sh
   uv run --active alembic upgrade head
   ```
   - PostgreSQL DSN: `postgresql+psycopg://media_user:change_me_local_dev_only@127.0.0.1:5432/media_platform`
   - S3/Silo Endpoint: `http://127.0.0.1:9000` (bucket `media-artifacts`, auto-created by `storage.ensure_bucket()`).

## 2. Visual, TTS & Visual QA Provider Configuration

Production CLIs (`run_media_worker.py`, `demo_render_short.py`, `run_real_visual_acceptance.py`) **NEVER** use or silently fall back to `SyntheticVisualAdapter`.

| Provider | Env Vars Required | Cost | Notes |
| :--- | :--- | :--- | :--- |
| **`sd_cpp`** | `VISUAL_PROVIDER=sd_cpp`, `SD_CPP_BIN`, `SD_CPP_MODEL` | `$0.00` | Local `stable-diffusion.cpp` Vulkan/CPU/Metal keyframes + FFmpeg 2.5D motion |
| **`pexels`** | `VISUAL_PROVIDER=pexels`, `PEXELS_API_KEY=...` | `$0.00` | Free vertical 9:16 HD stock video with metadata scoring & dedup |
| **`local_footage`** | `VISUAL_PROVIDER=local_footage`, `VISUAL_LOCAL_DIR=./clips` | `$0.00` | Local `.mp4`/`.mov` clips mapped via `scenes.json` or `scene_00.mp4` |
| **`wan2gp`** | `VISUAL_PROVIDER=wan2gp`, `WANGP_DIR` or `WANGP_MCP_URL` | `$0.00` | Local/remote GPU video generation |
| **`muapi` / `open_gen_ai`** | `VISUAL_PROVIDER=muapi`, `MUAPI_API_KEY=...`, `ALLOW_PAID_INFERENCE=true` | Paid | Cloud T2V/I2V/T2I (also requires Admin `ProviderPolicy.allow_paid_visuals=True`) |
| **`hybrid`** | `VISUAL_PROVIDER=hybrid`, `HYBRID_KEYFRAME_PROVIDER`, `HYBRID_VIDEO_PROVIDER` | Mixed | Local keyframes for all scenes + I2V video on hero scenes (`0,-1`) |
| **`veo` / `fal`** | `GEMINI_API_KEY` or `FAL_KEY`, `ALLOW_PAID_INFERENCE=true` | Paid | Cloud bespoke video adapters |

- **Local TTS (`VoiceStudio`):** Start VoiceStudio on `http://127.0.0.1:3900`. `run_media_worker.py` automatically probes `/health`, `/openapi.json`, and `/profiles` at startup, verifies saved profiles by default, and activates single-pass continuous narration fallback when persistent profiles are unavailable.
- **Multimodal Visual QA (`GeminiShotPlanVisualQAReviewer`):** Automatically enabled by `PlatformContainer` when `GEMINI_API_KEY` is configured and `gemini_free` passes `validate_free_visual_qa_profile()` (`is_paid_tier=False`, `fallback_profiles=()`). Inspects actual raster images or FFmpeg-sampled video frames (`20%`, `50%`, `80%`) with up to 2 bounded regenerations per scene.

## 3. Running Autonomous Episode Orchestration (`AutonomousFilmOrchestrator`)

Use `PlatformContainer.film_orchestrator` to drive serialized multi-episode production safely:
- Enforces tenant/channel/series ownership and serialized episode sequencing (Episode `N+1` blocked until Episode `N` is `APPROVED` or `PUBLISHED`).
- Deterministic UUIDv5 `ProductionRun` IDs from `(workspace_id, idempotency_key)` prevent duplicate runs/jobs on retries and reject conflicting inputs.
- Automatically recovers partial failures between Story Bible commit, `ProductionRun.production_package` persistence, and `RENDER_SHORT` job enqueueing.
- Delegates rendering strictly via `PostgresJobQueue` to `MediaRenderWorker` and halts at `AWAITING_APPROVAL` (never auto-approves or auto-publishes).

## 4. Running Acceptance Tests & Admin ProviderPolicy

```powershell
# 3-scene real-visual acceptance (clock, brass filings, cellar latch)
$env:VISUAL_PROVIDER="sd_cpp"
uv run --active python scripts/run_real_visual_acceptance.py --tts voicestudio --tts-speed 0.94 --bgm-volume 0.10

# Continuity, voice-lock, and <=300s film-cap acceptance
uv run --active python scripts/run_continuity_acceptance.py

# Manage per-channel Admin ProviderPolicy allowlists
uv run --active python scripts/manage_provider_policy.py --help
```

**Required Outputs to Inspect:**
1. `output/visual_contact_sheet.png` + `output/visual_contact_sheet_review.json` — Confirm real scene-relevant visuals, `Tech:PASS`, and `QA:PASS` / review flags.
2. `output/visual_qa_report.json` — Inspect per-scene multimodal check evidence and regeneration counts.
3. `output/final_short.mp4` — Confirm synced narration, mobile-safe subtitles (`MarginV >= 420`), `-14 LUFS` audio, and smooth transitions.

## 5. Running the Autonomous Render Worker (`MediaRenderWorker`)

`run_media_worker.py` automatically wires `FILM_DURATION_POLICY` (`<= 300s` hard cap), `container.visual_qa_reviewer`, `container.visual_reference_resolver`, and `container.checkpoint_store` (resuming completed stages across retries and scratch-directory deletion).

```powershell
# Local dev bootstrap (single job)
$env:VISUAL_PROVIDER="sd_cpp"
uv run --active python scripts/run_media_worker.py --once --visuals sd_cpp --tts voicestudio --trust-local-probe

# Production continuous execution
uv run --active python scripts/run_media_worker.py `
  --worker-id "<UUID>" `
  --worker-token "<TOKEN>" `
  --visuals sd_cpp `
  --tts voicestudio --tts-speed 0.94 --bgm-volume 0.10 `
  --aligner whisper --whisper-model base.en
```
*Rules:* `--trust-local-probe` is forbidden outside `APP_ENV=development`. Never supply only `--worker-id` without `--worker-token` (or vice versa).

## 6. Safe Storage Orphan Garbage Collection & Model Smoke Tests

```python
from media_platform.control.storage_gc import ArtifactGarbageCollector
from media_platform.runtime import PlatformContainer

with PlatformContainer.from_settings() as container:
    gc = ArtifactGarbageCollector(
        session_factory=container.session_factory,
        storage=container.storage,
    )
    preview = gc.sweep_workspace(workspace_id=ws_id, dry_run=True)
    report = gc.sweep_workspace(workspace_id=ws_id, dry_run=False)
```

Optional local neural model smoke test (outside CI):
```powershell
uv run --active python scripts/smoke_test_local_models.py `
  --kokoro-model .\.cache\models\kokoro\kokoro-v1.0.onnx `
  --kokoro-voices .\.cache\models\kokoro\voices-v1.0.bin `
  --whisper-model base.en
```
