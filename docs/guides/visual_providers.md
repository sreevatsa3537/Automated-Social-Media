# Real Visual Providers, Open-Generative-AI, VoiceStudio & Admin Governance Guide

Production rendering **never** uses or falls back to `SyntheticVisualAdapter`. Every channel is governed by an Admin `ProviderPolicy` (`scripts/manage_provider_policy.py`) controlling which visual, TTS, alignment, and LLM providers are permitted.

---

## 1. Supported Visual Providers (`VISUAL_PROVIDER`)

### Option 1 — AI-First Stack (`Anil-matcha/Open-Generative-AI` + Cloud AI Video)

| Provider | Engine | Required Env Vars | Cost & Hardware |
| :--- | :--- | :--- | :--- |
| **`sd_cpp`** | Open-Generative-AI bundled `sd-cli` (`stable-diffusion.cpp`: Z-Image Turbo/Base, FLUX GGUF, SDXL, SD 1.5) | `VISUAL_PROVIDER=sd_cpp` (+ optional `OPEN_GENERATIVE_AI_LOCAL_AI_DIR` or `SD_CPP_MODEL` / `SD_CPP_BIN`) | **$0.00** local via Vulkan (Intel Arc/AMD), Metal, CUDA, or CPU |
| **`muapi`** / **`open_gen_ai`** | Open-Generative-AI MuAPI.ai REST gateway (420+ models: Seedance 2.0, Kling v2.1 I2V, Veo 3, Wan 2.6, Hailuo 2.3, Grok Imagine, Nano Banana 2, FLUX) | `VISUAL_PROVIDER=muapi`, `MUAPI_API_KEY`, `ALLOW_PAID_INFERENCE=true` | Pay-per-use MuAPI credits |
| **`hybrid`** | Two-stage Keyframe -> Image-to-Video (`sd_cpp` `$0.00` keyframes for all scenes + `muapi`/`wan2gp`/`fal`/`veo` I2V on hero scenes `0,-1`) | `VISUAL_PROVIDER=hybrid`, `HYBRID_KEYFRAME_PROVIDER=sd_cpp`, `HYBRID_VIDEO_PROVIDER=muapi` | **~$0.30–$0.60/Short** (zero wasted retakes) |
| **`wan2gp`** | Open-Generative-AI Wan2GP (Wan 2.1/2.2, Hunyuan 1.5, LTX-2 via remote MCP HTTP or local GPU CLI) | `VISUAL_PROVIDER=wan2gp`, `WANGP_MCP_URL` *(or `WANGP_DIR`)* | **$0.00** on NVIDIA CUDA / AMD ROCm GPU host |
| **`veo`** / **`fal`** | Direct Google Gemini Veo / fal.ai Queue REST | `GEMINI_API_KEY` or `FAL_KEY` + `ALLOW_PAID_INFERENCE=true` | Pay-per-use |

### Option 2 — Retained Stock & Local Footage

| Provider | Engine | Required Env Vars | Cost |
| :--- | :--- | :--- | :--- |
| **`pexels`** | Pexels portrait HD stock video API with semantic scoring & dedup | `VISUAL_PROVIDER=pexels`, `PEXELS_API_KEY` | **$0.00** (200 req/hr) |
| **`local_footage`** | Curated local `.mp4`/`.mov` clips (`scenes.json` or `scene_00.mp4`) | `VISUAL_PROVIDER=local_footage`, `VISUAL_LOCAL_DIR` | **$0.00** |

---

## 2. Local Neural TTS (`debpalash/VoiceStudio`) & Free LLM (`freellmapi`)

- **VoiceStudio (`--tts voicestudio`):** Run VoiceStudio locally (`http://127.0.0.1:3900`, Vulkan acceleration on Intel Arc / CPU fallback at `$0.00`). Set `VOICESTUDIO_BASE_URL` and `VOICESTUDIO_MODEL=omnivoice` in `.env`.
- **FreeLLMAPI (`freellmapi_free`):** Point `OPENAI_COMPAT_BASE_URL` in `.env` at your local FreeLLMAPI `/v1` router and use profile `freellmapi_free` in `config/model_profiles.yaml` (`$0.00`).

---

## 3. Admin Provider Governance CLI (`scripts/manage_provider_policy.py`)

Lock any channel to your chosen providers and visual mode (persisted in PostgreSQL with `PROVIDER_POLICY_UPDATED` audit logging; `synthetic` is permanently forbidden):

```powershell
# Example A: 100% $0.00 Local Open-Generative-AI sd_cpp + VoiceStudio + FreeLLMAPI
uv run --active python scripts/manage_provider_policy.py set `
  --workspace-id "<WS_UUID>" --channel-id "<CH_UUID>" --actor owner `
  --visual-mode LOCAL_AI_KEYFRAME `
  --allow-visuals sd_cpp,muapi,hybrid `
  --primary-keyframe sd_cpp --primary-tts voicestudio `
  --primary-llm-profile freellmapi_free

# Example B: Retained Option 2 (Pexels / local footage)
uv run --active python scripts/manage_provider_policy.py set `
  --workspace-id "<WS_UUID>" --channel-id "<CH_UUID>" --actor owner `
  --visual-mode STOCK_OR_LOCAL_VIDEO `
  --allow-visuals pexels,local_footage --primary-video pexels
```

---

## 4. Running the 3-Scene P0 Acceptance Test

```powershell
# 100% $0.00 Local AI (Open-Generative-AI sd.cpp Vulkan + VoiceStudio)
$env:VISUAL_PROVIDER="sd_cpp"
uv run --active python scripts/run_real_visual_acceptance.py --tts voicestudio

# Hybrid AI (sd.cpp keyframes + MuAPI I2V on Hook & Climax)
$env:VISUAL_PROVIDER="hybrid"
$env:MUAPI_API_KEY="YOUR_MUAPI_KEY"
$env:ALLOW_PAID_INFERENCE="true"
uv run --active python scripts/run_real_visual_acceptance.py --tts voicestudio
```
