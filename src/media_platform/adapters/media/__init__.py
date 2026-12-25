"""Local & external media adapters obeying `ports/media.py`."""

from media_platform.adapters.media.kokoro_tts import KokoroOnnxTTSAdapter
from media_platform.adapters.media.piper_tts import PiperTTSAdapter
from media_platform.adapters.media.synthetic import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)
from media_platform.adapters.media.visual_providers import (
    FalVideoAdapter,
    GeminiVeoVideoAdapter,
    LocalFootageDirectoryAdapter,
    PexelsVideoAdapter,
    build_visual_adapter,
)
from media_platform.adapters.media.whisper_aligner import (
    FasterWhisperAlignmentAdapter,
    align_asr_words_to_transcript,
)

__all__ = [
    "FalVideoAdapter",
    "FasterWhisperAlignmentAdapter",
    "GeminiVeoVideoAdapter",
    "KokoroOnnxTTSAdapter",
    "LocalFootageDirectoryAdapter",
    "PexelsVideoAdapter",
    "PiperTTSAdapter",
    "ProportionalAlignmentAdapter",
    "SyntheticBGMAdapter",
    "SyntheticTTSAdapter",
    "SyntheticVisualAdapter",
    "align_asr_words_to_transcript",
    "build_visual_adapter",
]
