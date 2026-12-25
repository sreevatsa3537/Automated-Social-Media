"""Local media adapters obeying `ports/media.py` (deterministic + Piper/Kokoro/faster-whisper)."""

from media_platform.adapters.media.kokoro_tts import KokoroOnnxTTSAdapter
from media_platform.adapters.media.piper_tts import PiperTTSAdapter
from media_platform.adapters.media.synthetic import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)
from media_platform.adapters.media.whisper_aligner import (
    FasterWhisperAlignmentAdapter,
    align_asr_words_to_transcript,
)

__all__ = [
    "FasterWhisperAlignmentAdapter",
    "KokoroOnnxTTSAdapter",
    "PiperTTSAdapter",
    "ProportionalAlignmentAdapter",
    "SyntheticBGMAdapter",
    "SyntheticTTSAdapter",
    "SyntheticVisualAdapter",
    "align_asr_words_to_transcript",
]
