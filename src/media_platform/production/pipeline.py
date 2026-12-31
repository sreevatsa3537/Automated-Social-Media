"""End-to-end deterministic Phase 4 media production pipeline (ProductionPackageV1 & V2)."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import uuid
from pathlib import Path
from typing import Any

from media_platform.contracts.asset_manifest import (
    AssetInputRecord,
    AssetManifestV2,
    AudioMixProvenance,
    RenderSpec,
    derive_deterministic_artifact_id,
)
from media_platform.contracts.production_package import (
    NarratorVoiceConfig,
    ProductionPackage,
)
from media_platform.core.config import safe_resolve_path
from media_platform.core.constants import MAX_FILM_DURATION_FLOAT
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.ports.media import (
    BGMProviderPort,
    ConfigurableTTSProviderPort,
    ForcedAlignmentPort,
    SceneVisualPromptSpec,
    SceneVisualResult,
    SpeechSynthesisResult,
    TTSProviderPort,
    VisualGeneratorPort,
    VisualMediaType,
    VisualSemanticReviewerPort,
    WordTiming,
    build_scene_visual_prompt,
    encode_scene_continuity_context,
)
from media_platform.ports.storage import (
    ArtifactRef,
    ObjectStoragePort,
    build_content_addressed_key,
)
from media_platform.production.audio import (
    FFmpegAudioMixer,
    build_padded_voice_track,
    split_continuous_narration_to_scenes,
)
from media_platform.production.cancellation import CancellationToken
from media_platform.production.planner import ScenePlanner, resolve_scene_timings
from media_platform.production.policy import DEFAULT_DURATION_POLICY, ProductionDurationPolicy
from media_platform.production.qa import TechnicalQAGate
from media_platform.production.renderer import FFmpegRenderer
from media_platform.production.schemas import PlannedScene, ProductionResult, SceneBuildPlan
from media_platform.production.subtitles import compile_ass_subtitles
from media_platform.production.visual_validation import (
    VisualAssetValidator,
    generate_visual_contact_sheet,
    run_visual_semantic_audit,
)

logger = get_logger(__name__)

_CHUNK_SIZE = 1024 * 1024


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _check_cancel(token: CancellationToken | None, stage: str) -> None:
    if token is not None:
        token.raise_if_cancelled(stage)


def _visual_adapter_accepts_reference_image(adapter: VisualGeneratorPort) -> bool:
    try:
        sig = inspect.signature(adapter.generate_scene_visual)
    except (TypeError, ValueError):
        return False
    return "reference_image_path" in sig.parameters


def _resolve_scene_voice_config(
    plan: SceneBuildPlan,
    scene: PlannedScene,
) -> NarratorVoiceConfig | None:
    """Select character-specific voice when speaker differs from NARRATOR, else locked narrator."""
    speaker_key = scene.speaker.strip()
    if speaker_key.upper() != "NARRATOR" and speaker_key in plan.character_voices:
        return plan.character_voices[speaker_key]
    return plan.narrator


class MediaProductionPipeline:
    """Deterministic Production Plane pipeline transforming ProductionPackage into verified MP4."""

    def __init__(
        self,
        *,
        tts: TTSProviderPort,
        aligner: ForcedAlignmentPort,
        visuals: VisualGeneratorPort,
        bgm: BGMProviderPort,
        storage: ObjectStoragePort,
        planner: ScenePlanner | None = None,
        audio_mixer: FFmpegAudioMixer | None = None,
        renderer: FFmpegRenderer | None = None,
        qa_gate: TechnicalQAGate | None = None,
        duration_policy: ProductionDurationPolicy | None = None,
        visual_validator: VisualAssetValidator | None = None,
        semantic_reviewer: VisualSemanticReviewerPort | None = None,
        allow_placeholder_visuals: bool = False,
        require_video_visuals: bool = False,
        continuous_narration_fallback: bool = False,
        platform_git_sha: str = "devlocal",
    ) -> None:
        self._tts = tts
        self._aligner = aligner
        self._visuals = visuals
        self._bgm = bgm
        self._storage = storage
        self._duration_policy = (
            duration_policy
            if duration_policy is not None
            else (planner.duration_policy if planner is not None else DEFAULT_DURATION_POLICY)
        )
        self._planner = planner or ScenePlanner(duration_policy=self._duration_policy)
        self._audio_mixer = audio_mixer or FFmpegAudioMixer()
        self._renderer = renderer or FFmpegRenderer()
        self._qa_gate = qa_gate or TechnicalQAGate()
        self._allow_placeholder_visuals = allow_placeholder_visuals
        self._require_video_visuals = require_video_visuals
        self._continuous_narration_fallback = continuous_narration_fallback
        self._semantic_reviewer = semantic_reviewer
        self._visual_validator = visual_validator or VisualAssetValidator(
            allow_placeholder_visuals=allow_placeholder_visuals,
            require_video_footage=require_video_visuals,
        )
        self._platform_git_sha = platform_git_sha.strip() or "devlocal"

    @property
    def duration_policy(self) -> ProductionDurationPolicy:
        return self._duration_policy

    def _synthesize_with_resolved_voice(
        self,
        *,
        text: str,
        fallback_voice_id: str,
        voice_config: NarratorVoiceConfig | None,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        """Propagate full `NarratorVoiceConfig` to configurable adapters, else pass voice_id."""
        if voice_config is not None and isinstance(self._tts, ConfigurableTTSProviderPort):
            return self._tts.synthesize_with_config(
                text=text,
                voice_config=voice_config,
                output_path=output_path,
            )
        effective_voice_id = (
            voice_config.voice_profile_id if voice_config is not None else fallback_voice_id
        )
        return self._tts.synthesize(
            text=text,
            voice_id=effective_voice_id,
            output_path=output_path,
        )

    def _upload_content_addressed_verified(
        self,
        *,
        workspace_id: uuid.UUID,
        local_path: Path,
        artifact_type: str,
        extension: str,
        content_type: str,
        expected_dto_sha256: str | None = None,
    ) -> ArtifactRef:
        """Independently hash file bytes on disk, cross-check adapter DTO, and upload verified."""
        actual_sha = _sha256_file(local_path)
        if expected_dto_sha256 is not None and not hmac.compare_digest(
            actual_sha, expected_dto_sha256.lower()
        ):
            msg = (
                f"Adapter SHA-256 mismatch for {artifact_type} ({local_path.name}): "
                "file bytes on disk disagree with adapter DTO."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "artifact_type": artifact_type,
                    "actual_sha256": actual_sha,
                    "reported_sha256": expected_dto_sha256.lower(),
                },
            )

        key = build_content_addressed_key(
            workspace_id=workspace_id,
            artifact_type=artifact_type,
            sha256_hash=actual_sha,
            extension=extension,
        )
        ref = self._storage.upload_file_verified(
            local_path,
            key,
            content_type=content_type,
            immutable=True,
        )
        if not hmac.compare_digest(ref.sha256_hash.lower(), actual_sha):
            msg = (
                f"Storage upload verification mismatch for {artifact_type}: "
                "storage ref SHA-256 differs from verified local bytes."
            )
            raise SecurityViolationError(
                msg,
                context={
                    "artifact_type": artifact_type,
                    "expected_sha256": actual_sha,
                    "storage_sha256": ref.sha256_hash.lower(),
                },
            )
        return ref

    def produce_package(
        self,
        *,
        package: ProductionPackage,
        production_run_id: uuid.UUID,
        work_dir: Path,
        prefer_qsv: bool = True,
        destination: str | None = None,
        cancellation_token: CancellationToken | None = None,
    ) -> ProductionResult:
        """Execute all deterministic stages with continuity locks, QA, and AssetManifestV2."""
        work_dir.mkdir(parents=True, exist_ok=True)
        resolved_work = work_dir.resolve()
        ws_id = package.workspace_id

        with bind_log_context(workspace_id=ws_id, production_run_id=production_run_id):
            _check_cancel(cancellation_token, "plan")
            logger.info(
                "production_pipeline_started",
                source_reference_id=package.source_reference_id,
                package_schema_version=package.schema_version,
                scene_count=len(package.scenes),
            )

            # 1. Plan scenes deterministically & run estimated-duration preflight before TTS
            plan = self._planner.plan(package, destination=destination)
            self._duration_policy.validate_preflight(plan, destination=destination)

            manifest_inputs: list[AssetInputRecord] = []
            uploaded_refs: list[ArtifactRef] = []

            # 2. Synthesize narration (per-scene with locked voice config, or single-pass fallback)
            scene_wav_paths: list[Path] = []
            voice_durations: list[float] = []
            scene_word_timings: list[tuple[WordTiming, ...]] = []

            scene_voice_configs = [_resolve_scene_voice_config(plan, s) for s in plan.scenes]
            distinct_voice_ids = {
                (cfg.voice_profile_id if cfg is not None else plan.voice_id)
                for cfg in scene_voice_configs
            }
            adapter_requires_single_pass = bool(
                getattr(self._tts, "requires_single_pass_narration", False)
            )
            use_single_pass = (
                self._continuous_narration_fallback or adapter_requires_single_pass
            ) and len(plan.scenes) > 1

            if use_single_pass and len(distinct_voice_ids) > 1:
                if adapter_requires_single_pass:
                    msg = (
                        "Multi-character voice casting requires persistent TTS profiles; "
                        "single-pass narration fallback cannot switch speakers mid-track."
                    )
                    raise ValidationGateError(
                        msg,
                        context={"distinct_voice_count": len(distinct_voice_ids)},
                    )
                # Explicit continuous fallback flag is bypassed when multiple distinct character
                # voices are explicitly configured so each speaker retains their own voice.
                use_single_pass = False

            if use_single_pass:
                _check_cancel(cancellation_token, "tts_single_pass")
                full_text = " ".join(s.narration_text for s in plan.scenes)
                full_wav = safe_resolve_path(resolved_work, "tts/full_narration.wav")
                full_tts_res = self._synthesize_with_resolved_voice(
                    text=full_text,
                    fallback_voice_id=plan.voice_id,
                    voice_config=scene_voice_configs[0],
                    output_path=full_wav,
                )
                _check_cancel(cancellation_token, "align_single_pass")
                full_align_json = safe_resolve_path(resolved_work, "align/full_narration.json")
                full_align_res = self._aligner.align(
                    audio_path=full_tts_res.audio_path,
                    transcript_text=full_text,
                    output_json_path=full_align_json,
                )
                seg_dir = safe_resolve_path(resolved_work, "tts/segments")
                scene_wav_paths, voice_durations, scene_word_timings = (
                    split_continuous_narration_to_scenes(
                        full_wav_path=full_tts_res.audio_path,
                        full_words=full_align_res.words,
                        scene_texts=[s.narration_text for s in plan.scenes],
                        output_dir=seg_dir,
                    )
                )
                for idx, (seg_wav, seg_words) in enumerate(
                    zip(scene_wav_paths, scene_word_timings, strict=True)
                ):
                    tts_ref = self._upload_content_addressed_verified(
                        workspace_id=ws_id,
                        local_path=seg_wav,
                        artifact_type="voice_tts",
                        extension="wav",
                        content_type="audio/wav",
                    )
                    uploaded_refs.append(tts_ref)
                    manifest_inputs.append(
                        AssetInputRecord(
                            role="voice_tts",
                            artifact_id=derive_deterministic_artifact_id(
                                workspace_id=ws_id,
                                production_run_id=production_run_id,
                                role="voice_tts",
                                slot=f"scene_{idx:02d}",
                                sha256_hash=tts_ref.sha256_hash,
                            ),
                            object_key=tts_ref.object_key,
                            sha256_hash=tts_ref.sha256_hash,
                            source_provider=full_tts_res.source_provider,
                            model_id=full_tts_res.model_id,
                            model_version=full_tts_res.model_version,
                            params_hash=full_tts_res.params_hash,
                        )
                    )
                    seg_align_path = safe_resolve_path(
                        resolved_work, f"align/scene_{idx:02d}.json"
                    )
                    seg_align_path.parent.mkdir(parents=True, exist_ok=True)
                    seg_align_path.write_text(
                        json.dumps(
                            {
                                "mode": "single_pass_segmented",
                                "words": [w.model_dump(mode="json") for w in seg_words],
                            },
                            sort_keys=True,
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    align_ref = self._upload_content_addressed_verified(
                        workspace_id=ws_id,
                        local_path=seg_align_path,
                        artifact_type="word_alignment",
                        extension="json",
                        content_type="application/json",
                    )
                    uploaded_refs.append(align_ref)
                    manifest_inputs.append(
                        AssetInputRecord(
                            role="word_alignment",
                            artifact_id=derive_deterministic_artifact_id(
                                workspace_id=ws_id,
                                production_run_id=production_run_id,
                                role="word_alignment",
                                slot=f"scene_{idx:02d}",
                                sha256_hash=align_ref.sha256_hash,
                            ),
                            object_key=align_ref.object_key,
                            sha256_hash=align_ref.sha256_hash,
                            source_provider=full_align_res.source_provider,
                            model_id=full_align_res.model_id,
                            model_version=full_align_res.model_version,
                            params_hash=full_align_res.params_hash,
                        )
                    )
            else:
                for scene, voice_cfg in zip(plan.scenes, scene_voice_configs, strict=True):
                    _check_cancel(cancellation_token, f"tts_scene_{scene.scene_index}")
                    wav_path = safe_resolve_path(
                        resolved_work, f"tts/scene_{scene.scene_index:02d}.wav"
                    )
                    tts_res = self._synthesize_with_resolved_voice(
                        text=scene.narration_text,
                        fallback_voice_id=plan.voice_id,
                        voice_config=voice_cfg,
                        output_path=wav_path,
                    )
                    _check_cancel(cancellation_token, f"tts_post_scene_{scene.scene_index}")
                    scene_wav_paths.append(tts_res.audio_path)
                    voice_durations.append(tts_res.duration_sec)

                    tts_ref = self._upload_content_addressed_verified(
                        workspace_id=ws_id,
                        local_path=tts_res.audio_path,
                        artifact_type="voice_tts",
                        extension="wav",
                        content_type="audio/wav",
                        expected_dto_sha256=tts_res.sha256_hash,
                    )
                    uploaded_refs.append(tts_ref)
                    manifest_inputs.append(
                        AssetInputRecord(
                            role="voice_tts",
                            artifact_id=derive_deterministic_artifact_id(
                                workspace_id=ws_id,
                                production_run_id=production_run_id,
                                role="voice_tts",
                                slot=f"scene_{scene.scene_index:02d}",
                                sha256_hash=tts_ref.sha256_hash,
                            ),
                            object_key=tts_ref.object_key,
                            sha256_hash=tts_ref.sha256_hash,
                            source_provider=tts_res.source_provider,
                            model_id=tts_res.model_id,
                            model_version=tts_res.model_version,
                            params_hash=tts_res.params_hash,
                        )
                    )

                    _check_cancel(cancellation_token, f"align_scene_{scene.scene_index}")
                    align_path = safe_resolve_path(
                        resolved_work, f"align/scene_{scene.scene_index:02d}.json"
                    )
                    align_res = self._aligner.align(
                        audio_path=tts_res.audio_path,
                        transcript_text=scene.narration_text,
                        output_json_path=align_path,
                    )
                    _check_cancel(cancellation_token, f"align_post_scene_{scene.scene_index}")
                    scene_word_timings.append(align_res.words)

                    align_ref = self._upload_content_addressed_verified(
                        workspace_id=ws_id,
                        local_path=align_res.transcript_path,
                        artifact_type="word_alignment",
                        extension="json",
                        content_type="application/json",
                        expected_dto_sha256=align_res.sha256_hash,
                    )
                    uploaded_refs.append(align_ref)
                    manifest_inputs.append(
                        AssetInputRecord(
                            role="word_alignment",
                            artifact_id=derive_deterministic_artifact_id(
                                workspace_id=ws_id,
                                production_run_id=production_run_id,
                                role="word_alignment",
                                slot=f"scene_{scene.scene_index:02d}",
                                sha256_hash=align_ref.sha256_hash,
                            ),
                            object_key=align_ref.object_key,
                            sha256_hash=align_ref.sha256_hash,
                            source_provider=align_res.source_provider,
                            model_id=align_res.model_id,
                            model_version=align_res.model_version,
                            params_hash=align_res.params_hash,
                        )
                    )

            # 3. Revalidate actual post-TTS timings against duration policy BEFORE visuals/mix
            _check_cancel(cancellation_token, "resolve_timings")
            slot_durations, clip_durations, eff_transitions, xfade_offsets = resolve_scene_timings(
                plan,
                voice_durations,
                duration_policy=self._duration_policy,
                destination=destination,
            )

            voice_master_path = safe_resolve_path(resolved_work, "audio/voice_master.wav")
            _, total_audio_dur = build_padded_voice_track(
                scene_wav_paths=scene_wav_paths,
                slot_durations_sec=slot_durations,
                output_path=voice_master_path,
            )
            voice_master_ref = self._upload_content_addressed_verified(
                workspace_id=ws_id,
                local_path=voice_master_path,
                artifact_type="voice_master",
                extension="wav",
                content_type="audio/wav",
            )
            uploaded_refs.append(voice_master_ref)
            voice_master_artifact_id = derive_deterministic_artifact_id(
                workspace_id=ws_id,
                production_run_id=production_run_id,
                role="voice_master",
                slot="master",
                sha256_hash=voice_master_ref.sha256_hash,
            )
            manifest_inputs.append(
                AssetInputRecord(
                    role="voice_master",
                    artifact_id=voice_master_artifact_id,
                    object_key=voice_master_ref.object_key,
                    sha256_hash=voice_master_ref.sha256_hash,
                    source_provider="media_platform_audio_builder",
                    model_id="padded-voice-master-v1",
                    model_version="1.0",
                    params_hash=hashlib.sha256(
                        json.dumps(slot_durations, separators=(",", ":")).encode()
                    ).hexdigest(),
                )
            )

            _check_cancel(cancellation_token, "subtitles")
            global_words: list[WordTiming] = []
            scene_offset_sec = 0.0
            for slot_dur, words in zip(slot_durations, scene_word_timings, strict=True):
                for wt in words:
                    shifted_start = round(scene_offset_sec + wt.start_sec, 3)
                    shifted_end = round(
                        min(scene_offset_sec + slot_dur, scene_offset_sec + wt.end_sec), 3
                    )
                    if shifted_end <= shifted_start:
                        shifted_end = round(shifted_start + 0.02, 3)
                    global_words.append(
                        WordTiming(
                            word=wt.word,
                            start_sec=shifted_start,
                            end_sec=shifted_end,
                        )
                    )
                scene_offset_sec += slot_dur

            ass_path = safe_resolve_path(resolved_work, "subtitles.ass")
            compile_ass_subtitles(
                words=global_words,
                output_path=ass_path,
                margin_v=plan.subtitle_margin_v,
                play_res_x=plan.width,
                play_res_y=plan.height,
            )
            ass_ref = self._upload_content_addressed_verified(
                workspace_id=ws_id,
                local_path=ass_path,
                artifact_type="subtitles_ass",
                extension="ass",
                content_type="text/plain; charset=utf-8",
            )
            uploaded_refs.append(ass_ref)
            manifest_inputs.append(
                AssetInputRecord(
                    role="subtitles_ass",
                    artifact_id=derive_deterministic_artifact_id(
                        workspace_id=ws_id,
                        production_run_id=production_run_id,
                        role="subtitles_ass",
                        slot="master",
                        sha256_hash=ass_ref.sha256_hash,
                    ),
                    object_key=ass_ref.object_key,
                    sha256_hash=ass_ref.sha256_hash,
                    source_provider="media_platform_ass_compiler",
                    model_id="ass-karaoke-v1",
                    model_version="1.0",
                    params_hash=hashlib.sha256(
                        f"margin_v={plan.subtitle_margin_v}:{plan.width}x{plan.height}".encode()
                    ).hexdigest(),
                )
            )

            # 4. Generate continuity-locked scene visuals (NEVER repeating hook_text blindly)
            scene_asset_paths: list[Path] = []
            scene_media_types: list[VisualMediaType] = []
            scene_visual_results: list[SceneVisualResult] = []
            prompt_specs: list[SceneVisualPromptSpec] = []
            visual_shas: list[str] = []
            supports_ref_img = _visual_adapter_accepts_reference_image(self._visuals)

            for scene, clip_dur in zip(plan.scenes, clip_durations, strict=True):
                _check_cancel(cancellation_token, f"visual_scene_{scene.scene_index}")
                continuity_ctx = encode_scene_continuity_context(
                    visual_continuity=plan.visual_continuity,
                    scene_continuity=scene.continuity,
                )
                spec = build_scene_visual_prompt(
                    scene_index=scene.scene_index,
                    visual_prompt=scene.visual_prompt,
                    narration_text=scene.narration_text,
                    camera_motion=scene.camera_motion,
                    target_duration_sec=clip_dur,
                    scene_context=continuity_ctx,
                )
                prompt_specs.append(spec)
                requested_out = safe_resolve_path(
                    resolved_work, f"visuals/scene_{scene.scene_index:02d}.png"
                )
                gen_kwargs: dict[str, Any] = {
                    "scene_index": scene.scene_index,
                    "visual_prompt": scene.visual_prompt,
                    "width": plan.width,
                    "height": plan.height,
                    "output_path": requested_out,
                    "narration_text": scene.narration_text,
                    "camera_motion": scene.camera_motion,
                    "target_duration_sec": clip_dur,
                    "scene_context": continuity_ctx,
                }
                if (
                    supports_ref_img
                    and scene.continuity is not None
                    and scene.continuity.reference_scene_index is not None
                    and 0 <= scene.continuity.reference_scene_index < len(scene_asset_paths)
                ):
                    ref_candidate = scene_asset_paths[scene.continuity.reference_scene_index]
                    if ref_candidate.suffix.lower() in {".png", ".jpg", ".jpeg"}:
                        gen_kwargs["reference_image_path"] = ref_candidate

                vis_res = self._visuals.generate_scene_visual(**gen_kwargs)
                _check_cancel(cancellation_token, f"visual_post_scene_{scene.scene_index}")
                scene_visual_results.append(vis_res)
                scene_asset_paths.append(vis_res.asset_path)
                scene_media_types.append(vis_res.media_type)

            visual_validation = self._visual_validator.validate_scene_assets(
                visual_results=scene_visual_results,
                prompt_specs=prompt_specs,
                cancellation_token=cancellation_token,
                strict=True,
            )
            semantic_audit = run_visual_semantic_audit(
                visual_results=scene_visual_results,
                prompt_specs=prompt_specs,
                reviewer=self._semantic_reviewer,
            )

            contact_sheet_path = safe_resolve_path(resolved_work, "output/visual_contact_sheet.png")
            contact_sheet_manifest_path = safe_resolve_path(
                resolved_work, "output/visual_contact_sheet_review.json"
            )
            generate_visual_contact_sheet(
                visual_results=scene_visual_results,
                output_path=contact_sheet_path,
                prompt_specs=prompt_specs,
                validation_summary=visual_validation,
                semantic_audit=semantic_audit,
                manifest_output_path=contact_sheet_manifest_path,
                cancellation_token=cancellation_token,
            )
            contact_sheet_ref = self._upload_content_addressed_verified(
                workspace_id=ws_id,
                local_path=contact_sheet_path,
                artifact_type="contact_sheet",
                extension="png",
                content_type="image/png",
            )

            for vis_res in scene_visual_results:
                ext = vis_res.asset_path.suffix.lstrip(".").lower() or (
                    "mp4" if vis_res.media_type == "video" else "png"
                )
                content_type = "video/mp4" if vis_res.media_type == "video" else "image/png"
                vis_ref = self._upload_content_addressed_verified(
                    workspace_id=ws_id,
                    local_path=vis_res.asset_path,
                    artifact_type="scene_visual",
                    extension=ext,
                    content_type=content_type,
                    expected_dto_sha256=vis_res.sha256_hash,
                )
                uploaded_refs.append(vis_ref)
                visual_shas.append(vis_ref.sha256_hash)
                manifest_inputs.append(
                    AssetInputRecord(
                        role="scene_visual",
                        artifact_id=derive_deterministic_artifact_id(
                            workspace_id=ws_id,
                            production_run_id=production_run_id,
                            role="scene_visual",
                            slot=f"scene_{vis_res.scene_index:02d}",
                            sha256_hash=vis_ref.sha256_hash,
                        ),
                        object_key=vis_ref.object_key,
                        sha256_hash=vis_ref.sha256_hash,
                        source_provider=vis_res.source_provider,
                        model_id=vis_res.model_id,
                        model_version=vis_res.model_version,
                        params_hash=vis_res.params_hash,
                    )
                )

            # 5. Generate BGM & execute two-pass -14 LUFS sidechain audio mix
            _check_cancel(cancellation_token, "bgm")
            bgm_path = safe_resolve_path(resolved_work, "audio/bgm_raw.wav")
            bgm_res = self._bgm.generate_bgm(
                mood=plan.bgm_mood,
                duration_sec=total_audio_dur + 1.0,
                output_path=bgm_path,
            )
            bgm_ref = self._upload_content_addressed_verified(
                workspace_id=ws_id,
                local_path=bgm_res.audio_path,
                artifact_type="bgm",
                extension="wav",
                content_type="audio/wav",
                expected_dto_sha256=bgm_res.sha256_hash,
            )
            uploaded_refs.append(bgm_ref)
            manifest_inputs.append(
                AssetInputRecord(
                    role="bgm",
                    artifact_id=derive_deterministic_artifact_id(
                        workspace_id=ws_id,
                        production_run_id=production_run_id,
                        role="bgm",
                        slot="master",
                        sha256_hash=bgm_ref.sha256_hash,
                    ),
                    object_key=bgm_ref.object_key,
                    sha256_hash=bgm_ref.sha256_hash,
                    source_provider=bgm_res.source_provider,
                    model_id=bgm_res.model_id,
                    model_version=bgm_res.model_version,
                    params_hash=bgm_res.params_hash,
                )
            )

            _check_cancel(cancellation_token, "audio_mix")
            mixed_audio_path = safe_resolve_path(resolved_work, "audio/mixed_master.wav")
            audio_mix_res = self._audio_mixer.mix_two_pass_lufs(
                voice_wav=voice_master_path,
                bgm_wav=bgm_res.audio_path,
                duration_sec=total_audio_dur,
                target_lufs=plan.target_lufs,
                output_wav=mixed_audio_path,
                cancellation_token=cancellation_token,
            )
            mixed_audio_ref = self._upload_content_addressed_verified(
                workspace_id=ws_id,
                local_path=audio_mix_res.mixed_audio_path,
                artifact_type="mixed_audio",
                extension="wav",
                content_type="audio/wav",
                expected_dto_sha256=audio_mix_res.sha256_hash,
            )
            uploaded_refs.append(mixed_audio_ref)
            mixed_audio_provenance_sha = hashlib.sha256(
                (
                    f"{voice_master_ref.sha256_hash}:{bgm_ref.sha256_hash}:"
                    f"{audio_mix_res.filtergraph_sha256}"
                ).encode()
            ).hexdigest()
            mixed_audio_artifact_id = derive_deterministic_artifact_id(
                workspace_id=ws_id,
                production_run_id=production_run_id,
                role="mixed_audio",
                slot="master",
                sha256_hash=mixed_audio_provenance_sha,
            )
            manifest_inputs.append(
                AssetInputRecord(
                    role="mixed_audio",
                    artifact_id=mixed_audio_artifact_id,
                    object_key=mixed_audio_ref.object_key,
                    sha256_hash=mixed_audio_ref.sha256_hash,
                    source_provider="media_platform_ffmpeg_audio_mixer",
                    model_id="ffmpeg-sidechain-loudnorm-v1",
                    model_version="1.0",
                    params_hash=audio_mix_res.filtergraph_sha256,
                )
            )

            # 6. Render final 9:16 MP4 (h264_qsv primary -> libx264 fallback)
            _check_cancel(cancellation_token, "render")
            final_mp4_path = safe_resolve_path(resolved_work, "output/final_short.mp4")
            render_res = self._renderer.render(
                plan=plan,
                scene_image_paths=scene_asset_paths,
                scene_media_types=scene_media_types,
                clip_durations=clip_durations,
                transition_durations=eff_transitions,
                xfade_offsets=xfade_offsets,
                mixed_audio_path=audio_mix_res.mixed_audio_path,
                ass_subtitle_path=ass_path,
                work_dir=resolved_work,
                output_mp4_path=final_mp4_path,
                prefer_qsv=prefer_qsv,
                cancellation_token=cancellation_token,
            )

            # 7. Run automated Technical QA Gate including independent <=300s duration check
            _check_cancel(cancellation_token, "qa_gate")
            effective_max_dur = min(
                MAX_FILM_DURATION_FLOAT,
                self._duration_policy.effective_max_total_duration_sec(
                    destination,
                    package_max_duration_sec=float(plan.max_film_duration_sec),
                ),
            )
            qa_report = self._qa_gate.inspect(
                video_path=render_res.video_path,
                expected_width=plan.width,
                expected_height=plan.height,
                expected_fps=plan.fps,
                target_lufs=plan.target_lufs,
                max_duration_sec=effective_max_dur,
                target_duration_sec=plan.target_duration_sec,
                strict=True,
                cancellation_token=cancellation_token,
            )
            qa_report_path = safe_resolve_path(resolved_work, "output/qa_report.json")
            qa_report_path.write_text(
                json.dumps(
                    qa_report.model_dump(mode="json"),
                    sort_keys=True,
                    indent=2,
                    ensure_ascii=True,
                ),
                encoding="utf-8",
            )
            qa_report_ref = self._upload_content_addressed_verified(
                workspace_id=ws_id,
                local_path=qa_report_path,
                artifact_type="qa_report",
                extension="json",
                content_type="application/json",
            )

            # 8. Upload final MP4 and emit deterministic AssetManifestV2
            _check_cancel(cancellation_token, "upload_final_video")
            final_video_ref = self._upload_content_addressed_verified(
                workspace_id=ws_id,
                local_path=render_res.video_path,
                artifact_type="final_video",
                extension="mp4",
                content_type="video/mp4",
                expected_dto_sha256=render_res.sha256_hash,
            )
            render_provenance_sha = hashlib.sha256(
                (
                    f"{plan.production_package_sha256}:{voice_master_ref.sha256_hash}:"
                    f"{bgm_ref.sha256_hash}:{ass_ref.sha256_hash}:"
                    f"{','.join(visual_shas)}:{render_res.filtergraph_sha256}:"
                    f"{render_res.video_encoder}"
                ).encode()
            ).hexdigest()
            final_video_artifact_id = derive_deterministic_artifact_id(
                workspace_id=ws_id,
                production_run_id=production_run_id,
                role="final_video",
                slot="final",
                sha256_hash=render_provenance_sha,
            )

            audio_provenance = AudioMixProvenance(
                voice_master_artifact_id=voice_master_artifact_id,
                voice_master_object_key=voice_master_ref.object_key,
                voice_master_sha256=voice_master_ref.sha256_hash,
                mixed_audio_artifact_id=mixed_audio_artifact_id,
                mixed_audio_object_key=mixed_audio_ref.object_key,
                mixed_audio_storage_uri=mixed_audio_ref.storage_uri,
                mixed_audio_sha256=mixed_audio_ref.sha256_hash,
                filtergraph_sha256=audio_mix_res.filtergraph_sha256,
                target_lufs=audio_mix_res.target_lufs,
                bgm_volume=audio_mix_res.bgm_volume,
                sample_rate_hz=audio_mix_res.sample_rate_hz,
                duration_sec=audio_mix_res.duration_sec,
                pass1_input_i=audio_mix_res.pass1_stats.input_i,
                pass1_input_tp=audio_mix_res.pass1_stats.input_tp,
                pass1_input_lra=audio_mix_res.pass1_stats.input_lra,
                pass1_input_thresh=audio_mix_res.pass1_stats.input_thresh,
                pass1_target_offset=audio_mix_res.pass1_stats.target_offset,
            )

            manifest = AssetManifestV2(
                workspace_id=ws_id,
                production_run_id=production_run_id,
                platform_git_sha=self._platform_git_sha,
                package_schema_version=plan.package_schema_version,
                production_package_sha256=plan.production_package_sha256,
                inputs=tuple(manifest_inputs),
                audio_mix=audio_provenance,
                render_spec=RenderSpec(
                    ffmpeg_version=render_res.ffmpeg_version,
                    video_encoder=render_res.video_encoder,
                    width=render_res.width,
                    height=render_res.height,
                    fps=render_res.fps,
                    target_lufs=plan.target_lufs,
                    filtergraph_sha256=render_res.filtergraph_sha256,
                ),
                final_video_artifact_id=final_video_artifact_id,
                final_video_sha256=final_video_ref.sha256_hash,
                qa_report_sha256=qa_report_ref.sha256_hash,
            )
            manifest_path = safe_resolve_path(resolved_work, "output/asset_manifest_v2.json")
            manifest_path.write_text(
                json.dumps(
                    manifest.model_dump(mode="json"),
                    sort_keys=True,
                    indent=2,
                    ensure_ascii=True,
                ),
                encoding="utf-8",
            )
            manifest_ref = self._upload_content_addressed_verified(
                workspace_id=ws_id,
                local_path=manifest_path,
                artifact_type="asset_manifest",
                extension="json",
                content_type="application/json",
            )
            manifest_sha = manifest.canonical_sha256()

            logger.info(
                "production_pipeline_completed",
                manifest_schema_version=manifest.manifest_schema_version,
                video_encoder=render_res.video_encoder,
                final_video_sha256=final_video_ref.sha256_hash,
                mixed_audio_sha256=mixed_audio_ref.sha256_hash,
                manifest_sha256=manifest_sha,
                contact_sheet_key=contact_sheet_ref.object_key,
                semantic_audit_status=semantic_audit.status,
                av_sync_delta_ms=qa_report.av_sync_delta_ms,
                integrated_lufs=qa_report.integrated_lufs,
            )

            return ProductionResult(
                workspace_id=ws_id,
                production_run_id=production_run_id,
                final_video_path=render_res.video_path,
                final_video_ref=final_video_ref,
                manifest_ref=manifest_ref,
                qa_report_ref=qa_report_ref,
                voice_master_ref=voice_master_ref,
                mixed_audio_ref=mixed_audio_ref,
                manifest=manifest,
                manifest_sha256=manifest_sha,
                qa_report=qa_report,
                qa_report_sha256=qa_report_ref.sha256_hash,
                render_result=render_res,
                uploaded_input_refs=tuple(uploaded_refs),
                visual_validation=visual_validation,
                visual_semantic_audit=semantic_audit,
                contact_sheet_path=contact_sheet_path,
                contact_sheet_ref=contact_sheet_ref,
                contact_sheet_manifest_path=contact_sheet_manifest_path,
                scene_visual_results=tuple(scene_visual_results),
            )
