"""Canonical SHA-256 step fingerprints for resumable Production Plane stages.

Every fingerprint hashes all material upstream inputs so any change in text, voice settings,
ShotPlan, reference images, provider configuration, audio stems, subtitles, or render specs
invalidates downstream checkpoints cleanly. Never hashes bare filenames or scene indices alone.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from media_platform.contracts.production_package import NarratorVoiceConfig

CHECKPOINT_FINGERPRINT_VERSION = "v1"


def _canonical_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(
        {"version": CHECKPOINT_FINGERPRINT_VERSION, **payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_tts_fingerprint(
    *,
    narration_text: str,
    voice_id: str,
    voice_config: NarratorVoiceConfig | None,
    provider_name: str,
    extra_params: dict[str, Any] | None = None,
) -> str:
    """Fingerprint a TTS stage from text, provider, voice ID, and voice configuration."""
    return _canonical_sha256(
        {
            "stage": "tts",
            "narration_text": narration_text.strip(),
            "voice_id": voice_id.strip(),
            "voice_config": (
                voice_config.model_dump(mode="json") if voice_config is not None else None
            ),
            "provider_name": provider_name.strip(),
            "extra_params": dict(extra_params or {}),
        }
    )


def compute_alignment_fingerprint(
    *,
    audio_sha256: str,
    transcript_text: str,
    aligner_name: str,
    extra_params: dict[str, Any] | None = None,
) -> str:
    """Fingerprint forced alignment from exact audio SHA-256, transcript, and aligner."""
    return _canonical_sha256(
        {
            "stage": "alignment",
            "audio_sha256": audio_sha256.lower(),
            "transcript_text": transcript_text.strip(),
            "aligner_name": aligner_name.strip(),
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
    extra_params: dict[str, Any] | None = None,
) -> str:
    """Fingerprint scene visual generation from prompt, ShotPlan, references, and params."""
    return _canonical_sha256(
        {
            "stage": "scene_visual",
            "compiled_prompt": compiled_prompt.strip(),
            "shot_plan_sha256": shot_plan_sha256.lower(),
            "reference_image_sha256s": [h.lower() for h in reference_image_sha256s],
            "provider_name": provider_name.strip(),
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
    contract_version: str = "v1",
) -> str:
    """Fingerprint multimodal visual QA from visual hash, ShotPlan hash, narration, and reviewer."""
    return _canonical_sha256(
        {
            "stage": "visual_qa",
            "visual_sha256": visual_sha256.lower(),
            "shot_plan_sha256": shot_plan_sha256.lower(),
            "narration_text": narration_text.strip(),
            "reviewer_provider": reviewer_provider.strip(),
            "reviewer_profile": reviewer_profile.strip(),
            "contract_version": contract_version.strip(),
        }
    )


def compute_bgm_fingerprint(
    *,
    mood: str,
    duration_sec: float,
    provider_name: str,
) -> str:
    """Fingerprint BGM generation from mood, target duration, and provider."""
    return _canonical_sha256(
        {
            "stage": "bgm",
            "mood": mood.strip(),
            "duration_sec": round(float(duration_sec), 3),
            "provider_name": provider_name.strip(),
        }
    )


def compute_audio_mix_fingerprint(
    *,
    voice_master_sha256: str,
    bgm_sha256: str,
    duration_sec: float,
    target_lufs: float,
    bgm_volume: float,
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
        }
    )
