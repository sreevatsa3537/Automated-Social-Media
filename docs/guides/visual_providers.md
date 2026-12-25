# Real Visual Footage Providers & Configuration Guide

Production rendering **never** uses or falls back to `SyntheticVisualAdapter` geometric backgrounds. Every scene must be backed by genuine, validated video footage retrieved or generated via a configured provider.

---

## Supported Visual Providers (`VISUAL_PROVIDER`)

| Provider | Type | Required Env Vars | Estimated Cost | Best For |
| :--- | :--- | :--- | :--- | :--- |
| **`pexels`** | Real vertical 9:16 stock video API (with semantic scoring & cross-scene dedup) | `VISUAL_PROVIDER=pexels`, `PEXELS_API_KEY` | **$0.00** (free API tier: 200 req/hr, 20k req/mo) | Immediate $0.00 real-footage production & acceptance testing |
| **`veo`** | Google Gemini Veo text-to-video (`veo-3.0-generate-001` / `veo-2.0-generate-001`) | `VISUAL_PROVIDER=veo`, `GEMINI_API_KEY`, `ALLOW_PAID_INFERENCE=true` | ~$0.35–$0.75/sec (~$5–$10 per 3-scene Short) | Exact bespoke macro/thriller scenes ("brass filings glittered", "cellar latch clicked") |
| **`fal`** | fal.ai Queue REST text-to-video (`fal-ai/wan/v2.1/1.3b/text-to-video`, Kling, LTX) | `VISUAL_PROVIDER=fal`, `FAL_KEY`, `ALLOW_PAID_INFERENCE=true` | ~$0.05–$0.40 per 5s clip (~$0.15–$1.20 per 3-scene Short) | Lower-cost bespoke AI text-to-video |
| **`local_footage`** | Curated/locally generated `.mp4`/`.mov` footage directory (`scenes.json` or `scene_00.mp4`) | `VISUAL_PROVIDER=local_footage`, `VISUAL_LOCAL_DIR` | **$0.00** | Local ComfyUI/Wan/LTX renders or custom footage libraries |

---

## Running the 3-Scene P0 Acceptance Verification

```powershell
# Option A: Free ($0.00) real portrait stock video via Pexels API
$env:VISUAL_PROVIDER="pexels"
$env:PEXELS_API_KEY="your_pexels_api_key"
uv run --active python scripts/run_real_visual_acceptance.py

# Option B: Bespoke AI text-to-video via Google Veo (requires paid inference opt-in)
$env:VISUAL_PROVIDER="veo"
$env:GEMINI_API_KEY="your_gemini_api_key"
$env:ALLOW_PAID_INFERENCE="true"
uv run --active python scripts/run_real_visual_acceptance.py

# Option C: Bespoke AI text-to-video via fal.ai (Wan 2.1 / Kling)
$env:VISUAL_PROVIDER="fal"
$env:FAL_KEY="your_fal_key"
$env:ALLOW_PAID_INFERENCE="true"
uv run --active python scripts/run_real_visual_acceptance.py
```

Inspect both generated outputs before marking a run approved:
1. `scratch/p0_acceptance/run_<id>/output/visual_contact_sheet.png` (3 frames per scene grid)
2. `scratch/p0_acceptance/run_<id>/output/final_short.mp4` (full 9:16 1080×1920 Short with synced narration & `.ass` subtitles)
3. `scratch/p0_acceptance/run_<id>/output/acceptance_report.json` (full per-scene prompt, provider ID, asset path, motion score, and semantic relevance report)
