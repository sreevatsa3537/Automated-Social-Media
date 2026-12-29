---
name: automated-pipeline-ops
description: End-to-end operational automation runbook for running Postgres 16 + S3/Silo, configuring real visual providers (Pexels/Veo/fal/local_footage), executing Fiction Engine, running the 3-scene acceptance test, operating MediaRenderWorker, and running ArtifactGarbageCollector. Load when executing or automating media production runs.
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

## 2. Real Visual Provider Configuration (Mandatory for Production)

Production CLIs (`run_media_worker.py`, `demo_render_short.py`, `run_real_visual_acceptance.py`) **NEVER** use or silently fall back to `SyntheticVisualAdapter`. Choose one real provider:

| Provider | Env Vars Required | Cost | Notes |
| :--- | :--- | :--- | :--- |
| **`pexels`** | `VISUAL_PROVIDER=pexels`, `PEXELS_API_KEY=...` | `$0.00` | Free vertical 9:16 HD stock video with keyword scoring & cross-scene dedup |
| **`veo`** | `VISUAL_PROVIDER=veo`, `GEMINI_API_KEY=...`, `ALLOW_PAID_INFERENCE=true` | ~$5–$10 / 3-scene Short | Bespoke Google Veo text-to-video |
| **`fal`** | `VISUAL_PROVIDER=fal`, `FAL_KEY=...`, `ALLOW_PAID_INFERENCE=true` | ~$0.15–$1.20 / Short | Bespoke fal.ai text-to-video (Wan 2.1 / Kling / LTX) |
| **`local_footage`** | `VISUAL_PROVIDER=local_footage`, `VISUAL_LOCAL_DIR=./path/to/clips` | `$0.00` | Local `.mp4`/`.mov` clips mapped via `scenes.json` or `scene_00.mp4` |

`VisualAssetValidator` enforces before FFmpeg composition:
- Blocks `is_placeholder=True` / `local_synthetic_visual` (`SecurityViolationError`)
- Requires valid stream dimensions (`>= 360x360`), sane aspect ratio, and video duration `>= 1.0s`
- Decodes RGB frames to block solid-color frames (`color_std < 4.0`), flat geometric bands (`flat_ratio > 0.90` & `edge_energy < 2.5`), and frozen videos (`motion_score < 0.5`)
- Blocks duplicate scene files via SHA-256, `provider_asset_id`, and 64-bit dHash Hamming distance (`<= 2`)
- Evaluates semantic keyword alignment (`>= 0.25`)
- Generates `output/visual_contact_sheet.png` (3 frames per scene).

## 3. Running the P0 3-Scene Real-Footage Acceptance Test

Tests the exact 3 thriller scenes (nighttime 2:14 AM clock, macro brass filings, cellar latch):

```powershell
$env:VISUAL_PROVIDER="pexels"
$env:PEXELS_API_KEY="YOUR_KEY"
uv run --active python scripts/run_real_visual_acceptance.py
```

**Required Outputs to Inspect:**
1. `scratch/p0_acceptance/run_<id>/output/visual_contact_sheet.png` — Visually confirm real scene-relevant footage across all 3 rows (no geometric placeholders).
2. `scratch/p0_acceptance/run_<id>/output/final_short.mp4` — Confirm synced narration, mobile-safe subtitles (`MarginV >= 420`), `-14 LUFS` audio, and smooth transitions.
3. `scratch/p0_acceptance/run_<id>/output/acceptance_report.json` — Inspect per-scene prompts, provider asset IDs, motion scores, relevance scores, and `qa_report.passed == true`.

## 4. Running the Autonomous Render Worker (`MediaRenderWorker`)

### Local Development Bootstrap (Single Job)
```powershell
$env:VISUAL_PROVIDER="pexels"
$env:PEXELS_API_KEY="YOUR_KEY"
uv run --active python scripts/run_media_worker.py --once --visuals pexels --trust-local-probe
```
*Note:* `--trust-local-probe` is strictly forbidden outside `APP_ENV=development`. Without it, new workers register with `capabilities=[]` until an operator promotes capabilities via `WorkerRegistryService.update_capabilities()`.

### Production / Continuous Execution (With Real Local TTS & Whisper)
```powershell
uv run --active python scripts/run_media_worker.py `
  --worker-id "<UUID>" `
  --worker-token "<TOKEN>" `
  --visuals pexels `
  --tts kokoro `
  --kokoro-model .\.cache\models\kokoro\kokoro-v1.0.onnx `
  --kokoro-voices .\.cache\models\kokoro\voices-v1.0.bin `
  --aligner whisper `
  --whisper-model base.en
```
*Rule:* Never supply only `--worker-id` without `--worker-token` (or vice versa); CLI fails closed rather than creating duplicate worker records.

## 5. Safe Storage Orphan Garbage Collection

Never manually delete individual content-addressed S3 keys after a failed run (other committed runs may reference identical assets). Instead, run `ArtifactGarbageCollector` when the workspace has no `LEASED`/`RUNNING` jobs:

```python
from media_platform.control.storage_gc import ArtifactGarbageCollector
from media_platform.runtime import PlatformContainer

with PlatformContainer.from_settings() as container:
    gc = ArtifactGarbageCollector(
        session_factory=container.session_factory,
        storage=container.storage,
    )
    # 1. Inspect orphans first
    preview = gc.sweep_workspace(workspace_id=ws_id, dry_run=True)
    # 2. Delete only unreferenced keys (auto-defers if any job is active; logs STORAGE_ORPHAN_GC)
    report = gc.sweep_workspace(workspace_id=ws_id, dry_run=False)
```

## 6. Optional Local Neural Model Smoke Tests

Keep multi-hundred-MB weights inside `./.cache/models/` (gitignored) and test them outside CI:
```powershell
uv run --active python scripts/smoke_test_local_models.py `
  --kokoro-model .\.cache\models\kokoro\kokoro-v1.0.onnx `
  --kokoro-voices .\.cache\models\kokoro\voices-v1.0.bin `
  --whisper-model base.en
```
