"""Local media adapters obeying `ports/media.py` (deterministic + Piper/Kokoro/faster-whisper)."""

from media_platform.adapters.media.kokoro_tts import KokoroOnnxTTSAdapter
from media_platform.adapters.media.piper_tts import PiperTTSAdapter
from media_platform.adapters.media.synthetic import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)
from media_platform.adapters.media.whisper_aligner import FasterWhisperAlignmentAdapter

__all__ = [
    "FasterWhisperAlignmentAdapter",
    "KokoroOnnxTTSAdapter",
    "PiperTTSAdapter",
    "ProportionalAlignmentAdapter",
    "SyntheticBGMAdapter",
    "SyntheticTTSAdapter",
    "SyntheticVisualAdapter",
]
