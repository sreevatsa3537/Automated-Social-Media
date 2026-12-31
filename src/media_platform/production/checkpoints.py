"""Canonical SHA-256 step fingerprints for resumable Production Plane stages.

Every fingerprint hashes all material upstream inputs — including resolved model identity,
model versions, model weight/asset digests where available, effective provider configuration,
QA reviewer/contract identity, and actual rendering configuration — so any upstream mutation
cleanly invalidates affected downstream checkpoints. Never uses bare filenames or scene indices.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from media_platform.contracts.production_package import NarratorVoiceConfig

CHECKPOINT_FINGERPRINT_VERSION = "v2"
_FULL_HASH_MAX_BYTES = 16 * 1024 * 1024
_BOUNDARY_SAMPLE_BYTES = 64 * 1024
_CHUNK_SIZE = 1024 * 1024


def _canonical_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(
        {"version": CHECKPOINT_FINGERPRINT_VERSION, **payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode()
    return hashlib.sha256(raw).hexdigest()


def _normalize_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_normalize_scalar(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _normalize_scalar(v) for k, v in sorted(value.items())}
    return str(value)


def hash_model_asset_path(raw_path: Any) -> str | None:
    """Compute a deterministic digest for a local model/weight file without stalling on GB files."""
    if raw_path is None:
        return None
    path = raw_path if isinstance(raw_path, Path) else Path(str(raw_path))
    if not str(path).strip():
        return None
    if not path.is_file():
        return f"unresolved_path:{path}"
    size = path.stat().st_size
    digest = hashlib.sha256()
    if size <= _FULL_HASH_MAX_BYTES:
        with path.open("rb") as fh:
            while chunk := fh.read(_CHUNK_SIZE):
                digest.update(chunk)
        return f"sha256:{digest.hexdigest()}"
    # For large multi-GB weights (GGUF/ONNX/safetensors), hash size + head/tail 64 KiB
    digest.update(f"size:{size}:".encode())
    with path.open("rb") as fh:
        digest.update(fh.read(_BOUNDARY_SAMPLE_BYTES))
        fh.seek(max(0, size - _BOUNDARY_SAMPLE_BYTES))
        digest.update(fh.read(_BOUNDARY_SAMPLE_BYTES))
    return f"sampled_sha256:{digest.hexdigest()}"


def _custom_identity(obj: Any) -> dict[str, Any]:
    hook = getattr(obj, "checkpoint_identity", None)
    if callable(hook):
        raw = hook()
        if isinstance(raw, dict):
            return {str(k): _normalize_scalar(v) for k, v in raw.items()}
    return {}


def extract_tts_provider_identity(tts: Any) -> dict[str, Any]:
    """Extract resolved model ID, version, weight digests, and effective config from a TTS port."""
    ident: dict[str, Any] = {"class_name": type(tts).__name__}
    for attr in (
        "provider_name",
        "source_provider",
        "_model",
        "model_id",
        "_model_id",
        "model_version",
        "_model_version",
        "_speed",
        "_length_scale",
        "_lang",
        "_seed",
        "_instructions",
        "_base_url",
    ):
        val = getattr(tts, attr, None)
        if val is not None:
            ident[attr.lstrip("_")] = _normalize_scalar(val)
    for path_attr, key in (("_model_path", "model_digest"), ("_voices_path", "voices_digest")):
        raw_p = getattr(tts, path_attr, None)
        if raw_p is not None:
            ident[key] = hash_model_asset_path(raw_p)
    ident.update(_custom_identity(tts))
    return ident


def extract_aligner_identity(aligner: Any) -> dict[str, Any]:
    """Extract resolved model size, compute type, and weight digest from an alignment adapter."""
    ident: dict[str, Any] = {"class_name": type(aligner).__name__}
    for attr in (
        "source_provider",
        "model_id",
        "_model_id",
        "model_version",
        "_model_version",
        "_model_size",
        "_device",
        "_compute_type",
        "_fallback_on_mismatch",
    ):
        val = getattr(aligner, attr, None)
        if val is not None:
            ident[attr.lstrip("_")] = _normalize_scalar(val)
    raw_p = getattr(aligner, "_model_path", None)
    if raw_p is not None:
        ident["model_digest"] = hash_model_asset_path(raw_p)
    ident.update(_custom_identity(aligner))
    return ident


def extract_visual_provider_identity(visuals: Any) -> dict[str, Any]:
    """Extract resolved model, weight digests, and generation params from a visual adapter."""
    ident: dict[str, Any] = {"class_name": type(visuals).__name__}
    for attr in (
        "provider_name",
        "source_provider",
        "_model",
        "_model_id",
        "model_id",
        "_model_version",
        "model_version",
        "_steps",
        "_cfg_scale",
        "_sampling_method",
        "_gen_width",
        "_gen_height",
        "_mode",
        "_base_url",
    ):
        val = getattr(visuals, attr, None)
        if val is not None:
            ident[attr.lstrip("_")] = _normalize_scalar(val)
    for path_attr, key in (
        ("_model_path", "model_digest"),
        ("_vae_path", "vae_digest"),
        ("_llm_path", "llm_digest"),
    ):
        raw_p = getattr(visuals, path_attr, None)
        if raw_p is not None:
            ident[key] = hash_model_asset_path(raw_p)
    ident.update(_custom_identity(visuals))
    return ident


def extract_visual_qa_reviewer_identity(reviewer: Any) -> dict[str, Any]:
    """Extract reviewer class, profile, resolved model name, and contract settings."""
    ident: dict[str, Any] = {
        "class_name": type(reviewer).__name__,
        "profile_name": str(getattr(reviewer, "profile_name", "default")),
    }
    validated_prof = getattr(reviewer, "_validated_profile", None)
    if validated_prof is not None:
        ident["provider"] = str(getattr(validated_prof, "provider", ""))
        ident["model_name"] = str(getattr(validated_prof, "model_name", ""))
        ident["temperature"] = _normalize_scalar(getattr(validated_prof, "temperature", None))
    for attr in ("model_id", "_model_id", "_max_inline_image_bytes", "contract_version"):
        val = getattr(reviewer, attr, None)
        if val is not None:
            ident[attr.lstrip("_")] = _normalize_scalar(val)
    ident.update(_custom_identity(reviewer))
    return ident


def extract_bgm_provider_identity(bgm: Any) -> dict[str, Any]:
    """Extract resolved provider/model identity from a BGM adapter."""
    ident: dict[str, Any] = {"class_name": type(bgm).__name__}
    for attr in ("source_provider", "model_id", "_model_id", "model_version", "_model_version"):
        val = getattr(bgm, attr, None)
        if val is not None:
            ident[attr.lstrip("_")] = _normalize_scalar(val)
    ident.update(_custom_identity(bgm))
    return ident


def extract_renderer_identity(renderer: Any) -> dict[str, Any]:
    """Extract actual FFmpeg renderer configuration parameters."""
    ident: dict[str, Any] = {"class_name": type(renderer).__name__}
    for attr in ("_ffmpeg_bin", "_crf", "_preset", "_audio_bitrate", "_pixel_format"):
        val = getattr(renderer, attr, None)
        if val is not None:
            ident[attr.lstrip("_")] = _normalize_scalar(val)
    ident.update(_custom_identity(renderer))
    return ident


def compute_tts_fingerprint(
    *,
    narration_text: str,
    voice_id: str,
    voice_config: NarratorVoiceConfig | None,
    provider_name: str,
    provider_identity: dict[str, Any] | None = None,
    extra_params: dict[str, Any] | None = None,
) -> str:
    """Fingerprint a TTS stage from text, provider identity, voice ID, and voice config."""
    return _canonical_sha256(
        {
            "stage": "tts",
            "narration_text": narration_text.strip(),
            "voice_id": voice_id.strip(),
            "voice_config": (
                voice_config.model_dump(mode="json") if voice_config is not None else None
            ),
            "provider_name": provider_name.strip(),
            "provider_identity": dict(provider_identity or {}),
            "extra_params": dict(extra_params or {}),
        }
    )


def compute_alignment_fingerprint(
    *,
    audio_sha256: str,
    transcript_text: str,
    aligner_name: str,
    provider_identity: dict[str, Any] | None = None,
    extra_params: dict[str, Any] | None = None,
) -> str:
    """Fingerprint forced alignment from exact audio SHA-256, transcript, and aligner identity."""
    return _canonical_sha256(
        {
            "stage": "alignment",
            "audio_sha256": audio_sha256.lower(),
            "transcript_text": transcript_text.strip(),
            "aligner_name": aligner_name.strip(),
            "provider_identity": dict(provider_identity or {}),
            "extra_params": dict(extra_params or {}),
        }
    )


def compute_visual_fingerprint(
    *,
    compiled_prompt: str,
    shot_plan_sha256: str,
    reference_image_sha256s: Sequence[str],
    provider_name: str,
    width: int,
    height: int,
    target_duration_sec: float,
    camera_motion: str,
    provider_identity: dict[str, Any] | None = None,
    extra_params: dict[str, Any] | None = None,
) -> str:
    """Fingerprint scene visual generation from prompt, ShotPlan, references, and model identity."""
    return _canonical_sha256(
        {
            "stage": "scene_visual",
            "compiled_prompt": compiled_prompt.strip(),
            "shot_plan_sha256": shot_plan_sha256.lower(),
            "reference_image_sha256s": [h.lower() for h in reference_image_sha256s],
            "provider_name": provider_name.strip(),
            "provider_identity": dict(provider_identity or {}),
            "width": int(width),
            "height": int(height),
            "target_duration_sec": round(float(target_duration_sec), 3),
            "camera_motion": camera_motion.strip(),
            "extra_params": dict(extra_params or {}),
        }
    )


def compute_visual_qa_fingerprint(
    *,
    visual_sha256: str,
    shot_plan_sha256: str,
    narration_text: str,
    reviewer_provider: str,
    reviewer_profile: str,
    reviewer_identity: dict[str, Any] | None = None,
    contract_version: str = "v1",
) -> str:
    """Fingerprint multimodal visual QA from visual/ShotPlan hashes and reviewer/model identity."""
    return _canonical_sha256(
        {
            "stage": "visual_qa",
            "visual_sha256": visual_sha256.lower(),
            "shot_plan_sha256": shot_plan_sha256.lower(),
            "narration_text": narration_text.strip(),
            "reviewer_provider": reviewer_provider.strip(),
            "reviewer_profile": reviewer_profile.strip(),
            "reviewer_identity": dict(reviewer_identity or {}),
            "contract_version": contract_version.strip(),
        }
    )


def compute_bgm_fingerprint(
    *,
    mood: str,
    duration_sec: float,
    provider_name: str,
    provider_identity: dict[str, Any] | None = None,
) -> str:
    """Fingerprint BGM generation from mood, target duration, and provider identity."""
    return _canonical_sha256(
        {
            "stage": "bgm",
            "mood": mood.strip(),
            "duration_sec": round(float(duration_sec), 3),
            "provider_name": provider_name.strip(),
            "provider_identity": dict(provider_identity or {}),
        }
    )


def compute_audio_mix_fingerprint(
    *,
    voice_master_sha256: str,
    bgm_sha256: str,
    duration_sec: float,
    target_lufs: float,
    bgm_volume: float,
    extra_params: dict[str, Any] | None = None,
) -> str:
    """Fingerprint two-pass LUFS audio mixing from stem digests and mix settings."""
    return _canonical_sha256(
        {
            "stage": "audio_mix",
            "voice_master_sha256": voice_master_sha256.lower(),
            "bgm_sha256": bgm_sha256.lower(),
            "duration_sec": round(float(duration_sec), 3),
            "target_lufs": round(float(target_lufs), 3),
            "bgm_volume": round(float(bgm_volume), 4),
            "extra_params": dict(extra_params or {}),
        }
    )


def compute_final_render_fingerprint(
    *,
    scene_asset_sha256s: Sequence[str],
    scene_media_types: Sequence[str],
    clip_durations: Sequence[float],
    transition_durations: Sequence[float],
    xfade_offsets: Sequence[float],
    mixed_audio_sha256: str,
    subtitles_ass_sha256: str,
    width: int,
    height: int,
    fps: int,
    prefer_qsv: bool,
    ffmpeg_version: str,
    renderer_identity: dict[str, Any] | None = None,
) -> str:
    """Fingerprint final MP4 rendering from ordered inputs, audio/subtitles, and FFmpeg config."""
    return _canonical_sha256(
        {
            "stage": "final_render",
            "scene_asset_sha256s": [h.lower() for h in scene_asset_sha256s],
            "scene_media_types": list(scene_media_types),
            "clip_durations": [round(float(d), 3) for d in clip_durations],
            "transition_durations": [round(float(t), 3) for t in transition_durations],
            "xfade_offsets": [round(float(o), 4) for o in xfade_offsets],
            "mixed_audio_sha256": mixed_audio_sha256.lower(),
            "subtitles_ass_sha256": subtitles_ass_sha256.lower(),
            "width": int(width),
            "height": int(height),
            "fps": int(fps),
            "prefer_qsv": bool(prefer_qsv),
            "ffmpeg_version": ffmpeg_version.strip(),
            "renderer_identity": dict(renderer_identity or {}),
        }
    )
