"""Phase 4 Production Plane: deterministic media planning, subtitles, mixing, render, and QA."""

from media_platform.production.audio import (
    FFmpegAudioMixer,
    build_padded_voice_track,
    parse_loudnorm_json,
)
from media_platform.production.cancellation import (
    CancellationToken,
    ProductionCancelledError,
    run_cancellable_subprocess,
)
from media_platform.production.pipeline import MediaProductionPipeline
from media_platform.production.planner import (
    DEFAULT_FPS,
    DEFAULT_HEIGHT,
    DEFAULT_TRANSITION_SEC,
    DEFAULT_WIDTH,
    ScenePlanner,
    compute_xfade_offsets,
    resolve_scene_timings,
)
from media_platform.production.policy import (
    DEFAULT_DURATION_POLICY,
    ProductionDurationPolicy,
)
from media_platform.production.qa import (
    TechnicalQAGate,
    parse_blackdetect_total_sec,
    parse_ebur128_integrated_lufs,
    parse_ffprobe_streams,
    parse_silencedetect_max_sec,
)
from media_platform.production.renderer import (
    FFmpegRenderer,
    build_render_filtergraph,
    detect_ffmpeg_version,
)
from media_platform.production.schemas import (
    AudioMixResult,
    LoudnessStats,
    PlannedScene,
    ProductionResult,
    RenderResult,
    SceneBuildPlan,
    TechnicalQAReport,
)
from media_platform.production.subtitles import (
    MIN_SUBTITLE_MARGIN_V,
    compile_ass_subtitles,
    format_ass_timestamp,
    sanitize_ass_text,
)

__all__ = [
    "DEFAULT_DURATION_POLICY",
    "DEFAULT_FPS",
    "DEFAULT_HEIGHT",
    "DEFAULT_TRANSITION_SEC",
    "DEFAULT_WIDTH",
    "MIN_SUBTITLE_MARGIN_V",
    "AudioMixResult",
    "CancellationToken",
    "FFmpegAudioMixer",
    "FFmpegRenderer",
    "LoudnessStats",
    "MediaProductionPipeline",
    "PlannedScene",
    "ProductionCancelledError",
    "ProductionDurationPolicy",
    "ProductionResult",
    "RenderResult",
    "SceneBuildPlan",
    "ScenePlanner",
    "TechnicalQAGate",
    "TechnicalQAReport",
    "build_padded_voice_track",
    "build_render_filtergraph",
    "compile_ass_subtitles",
    "compute_xfade_offsets",
    "detect_ffmpeg_version",
    "format_ass_timestamp",
    "parse_blackdetect_total_sec",
    "parse_ebur128_integrated_lufs",
    "parse_ffprobe_streams",
    "parse_loudnorm_json",
    "parse_silencedetect_max_sec",
    "resolve_scene_timings",
    "run_cancellable_subprocess",
    "sanitize_ass_text",
]
