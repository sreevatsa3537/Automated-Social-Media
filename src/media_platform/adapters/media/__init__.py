"""Local & external media adapters obeying `ports/media.py`."""

from media_platform.adapters.media.kokoro_tts import KokoroOnnxTTSAdapter
from media_platform.adapters.media.open_gen_ai import (
    HybridKeyframeVideoAdapter,
    MuApiVisualAdapter,
    SdCliCapabilityReport,
    StableDiffusionCppAdapter,
    Wan2GPAdapter,
    discover_open_generative_ai_local_dir,
    probe_sd_cli_capabilities,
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
from media_platform.adapters.media.voicestudio_tts import (
    RESERVED_UNCONDITIONED_ALIASES,
    VoiceStudioCapabilityReport,
    VoiceStudioTTSAdapter,
)
from media_platform.adapters.media.whisper_aligner import (
    FasterWhisperAlignmentAdapter,
    align_asr_words_to_transcript,
)

__all__ = [
    "RESERVED_UNCONDITIONED_ALIASES",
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
    "SdCliCapabilityReport",
    "StableDiffusionCppAdapter",
    "SyntheticBGMAdapter",
    "SyntheticTTSAdapter",
    "SyntheticVisualAdapter",
    "VoiceStudioCapabilityReport",
    "VoiceStudioTTSAdapter",
    "Wan2GPAdapter",
    "align_asr_words_to_transcript",
    "build_visual_adapter",
    "discover_open_generative_ai_local_dir",
    "probe_sd_cli_capabilities",
]
