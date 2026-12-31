"""Phase 4 Production Plane: deterministic planning, validation, checkpoints, render, and QA."""

from media_platform.production.audio import (
    FFmpegAudioMixer,
    build_padded_voice_track,
    parse_loudnorm_json,
    split_continuous_narration_to_scenes,
)
from media_platform.production.cancellation import (
    CancellationToken,
    ProductionCancelledError,
    run_cancellable_subprocess,
)
from media_platform.production.checkpoints import (
    CHECKPOINT_FINGERPRINT_VERSION,
    compute_alignment_fingerprint,
    compute_audio_mix_fingerprint,
    compute_bgm_fingerprint,
    compute_final_render_fingerprint,
    compute_tts_fingerprint,
    compute_visual_fingerprint,
    compute_visual_qa_fingerprint,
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
    FILM_DURATION_POLICY,
    ProductionDurationPolicy,
)
from media_platform.production.qa import (
    TechnicalQAGate,
    parse_blackdetect_total_sec,
    parse_ebur128_integrated_lufs,
    parse_ffprobe_streams,
    parse_silencedetect_max_sec,
)
from media_platform.production.reference_selector import (
    ReferenceSelectionDecision,
    build_scene_reference_candidate,
    build_scene_visual_provenance_metadata,
    evaluate_reference_compatibility,
    select_compatible_visual_reference,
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
from media_platform.production.visual_prompt import compile_shot_plan_visual_prompt
from media_platform.production.visual_validation import (
    RelevanceEvidenceSource,
    SceneVisualValidationReport,
    VisualAssetValidator,
    VisualValidationSummary,
    evaluate_metadata_relevance,
    evaluate_semantic_relevance,
    generate_visual_contact_sheet,
    run_visual_semantic_audit,
)

__all__ = [
    "CHECKPOINT_FINGERPRINT_VERSION",
    "DEFAULT_DURATION_POLICY",
    "DEFAULT_FPS",
    "DEFAULT_HEIGHT",
    "DEFAULT_TRANSITION_SEC",
    "DEFAULT_WIDTH",
    "FILM_DURATION_POLICY",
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
    "ReferenceSelectionDecision",
    "RelevanceEvidenceSource",
    "RenderResult",
    "SceneBuildPlan",
    "ScenePlanner",
    "SceneVisualValidationReport",
    "TechnicalQAGate",
    "TechnicalQAReport",
    "VisualAssetValidator",
    "VisualValidationSummary",
    "build_padded_voice_track",
    "build_render_filtergraph",
    "build_scene_reference_candidate",
    "build_scene_visual_provenance_metadata",
    "compile_ass_subtitles",
    "compile_shot_plan_visual_prompt",
    "compute_alignment_fingerprint",
    "compute_audio_mix_fingerprint",
    "compute_bgm_fingerprint",
    "compute_final_render_fingerprint",
    "compute_tts_fingerprint",
    "compute_visual_fingerprint",
    "compute_visual_qa_fingerprint",
    "compute_xfade_offsets",
    "detect_ffmpeg_version",
    "evaluate_metadata_relevance",
    "evaluate_reference_compatibility",
    "evaluate_semantic_relevance",
    "format_ass_timestamp",
    "generate_visual_contact_sheet",
    "parse_blackdetect_total_sec",
    "parse_ebur128_integrated_lufs",
    "parse_ffprobe_streams",
    "parse_loudnorm_json",
    "parse_silencedetect_max_sec",
    "resolve_scene_timings",
    "run_cancellable_subprocess",
    "run_visual_semantic_audit",
    "sanitize_ass_text",
    "select_compatible_visual_reference",
    "split_continuous_narration_to_scenes",
]
