"""Local & external media adapters obeying `ports/media.py`."""

from media_platform.adapters.media.kokoro_tts import KokoroOnnxTTSAdapter
from media_platform.adapters.media.open_gen_ai import (
    HybridKeyframeVideoAdapter,
    MuApiVisualAdapter,
    StableDiffusionCppAdapter,
    Wan2GPAdapter,
    discover_open_generative_ai_local_dir,
)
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
from media_platform.adapters.media.voicestudio_tts import VoiceStudioTTSAdapter
from media_platform.adapters.media.whisper_aligner import (
    FasterWhisperAlignmentAdapter,
    align_asr_words_to_transcript,
)

__all__ = [
    "FalVideoAdapter",
    "FasterWhisperAlignmentAdapter",
    "GeminiVeoVideoAdapter",
    "HybridKeyframeVideoAdapter",
    "KokoroOnnxTTSAdapter",
    "LocalFootageDirectoryAdapter",
    "MuApiVisualAdapter",
    "PexelsVideoAdapter",
    "PiperTTSAdapter",
    "ProportionalAlignmentAdapter",
    "StableDiffusionCppAdapter",
    "SyntheticBGMAdapter",
    "SyntheticTTSAdapter",
    "SyntheticVisualAdapter",
    "VoiceStudioTTSAdapter",
    "Wan2GPAdapter",
    "align_asr_words_to_transcript",
    "build_visual_adapter",
    "discover_open_generative_ai_local_dir",
]
