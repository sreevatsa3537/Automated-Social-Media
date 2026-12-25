# Local Media Models & Optional Adapter Setup Guide

Regular unit, security, and CI integration tests run at `$0.00` using stdlib deterministic adapters (`SyntheticTTSAdapter`, `ProportionalAlignmentAdapter`, `SyntheticVisualAdapter`, `SyntheticBGMAdapter`). When deploying a single-laptop worker with real neural voice synthesis and speech alignment, install the optional engines below in your worker environment.

---

## 1. Piper TTS (`PiperTTSAdapter`)

- **Binary:** Install `piper-tts` (or download the standalone `piper` release binary) and ensure `piper` is on `PATH`.
- **Model Assets:** Place an `.onnx` voice checkpoint and matching `.onnx.json` config inside `./.cache/models/piper/` (gitignored).
- **Provenance:** `PiperTTSAdapter.validate_setup()` hashes the `.onnx` checkpoint (SHA-256) and records both `piper --version` and the checkpoint digest inside `AssetInputRecord.model_version` and `params_hash`.

## 2. Kokoro-82M ONNX (`KokoroOnnxTTSAdapter`)

- **Optional Dependency:** `uv pip install kokoro-onnx` (kept outside mandatory `pyproject.toml` dependencies so CI stays lightweight).
- **Model Assets:** Download `kokoro-v1.0.onnx` and `voices-v1.0.bin` into `./.cache/models/kokoro/`.
- **Provenance:** Hashes both `kokoro-v1.0.onnx` and `voices-v1.0.bin`, records `kokoro-onnx` distribution version, and resamples output to 48 kHz mono 16-bit PCM WAV.

## 3. faster-whisper Alignment (`FasterWhisperAlignmentAdapter`)

- **Optional Dependency:** `uv pip install faster-whisper`.
- **Transcript-Constrained Alignment Note:** `faster-whisper` performs ASR with word timestamps rather than phoneme-level acoustic forced alignment. `FasterWhisperAlignmentAdapter` aligns recognized tokens against the authoritative narration transcript via `difflib.SequenceMatcher`, preserves exact narration wording, detects omitted/inserted/reordered words, and **fails closed** (`ValidationGateError`) when match coverage drops below `min_match_ratio` (default `0.75`) unless `fallback_on_mismatch=True` is explicitly enabled.

## 4. Smoke-Testing Real Models Locally

```powershell
# Verify Piper checkpoint + 48 kHz normalization
uv run --active python scripts/smoke_test_local_models.py `
  --piper-model .\.cache\models\piper\en_US-lessac-medium.onnx

# Verify Kokoro ONNX + faster-whisper transcript-constrained alignment
uv run --active python scripts/smoke_test_local_models.py `
  --kokoro-model .\.cache\models\kokoro\kokoro-v1.0.onnx `
  --kokoro-voices .\.cache\models\kokoro\voices-v1.0.bin `
  --whisper-model base.en
```
