"""End-to-end deterministic Phase 4 media production pipeline consuming ProductionPackageV1."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

from media_platform.contracts.asset_manifest import (
    AssetInputRecord,
    AssetManifestV1,
    RenderSpec,
)
from media_platform.contracts.production_package import ProductionPackageV1
from media_platform.core.config import safe_resolve_path
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.ports.media import (
    BGMProviderPort,
    ForcedAlignmentPort,
    TTSProviderPort,
    VisualGeneratorPort,
    WordTiming,
)
from media_platform.ports.storage import (
    ArtifactRef,
    ObjectStoragePort,
    build_content_addressed_key,
)
from media_platform.production.audio import FFmpegAudioMixer, build_padded_voice_track
from media_platform.production.planner import ScenePlanner, resolve_scene_timings
from media_platform.production.qa import TechnicalQAGate
from media_platform.production.renderer import FFmpegRenderer
from media_platform.production.schemas import ProductionResult
from media_platform.production.subtitles import compile_ass_subtitles

logger = get_logger(__name__)

_CHUNK_SIZE = 1024 * 1024


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


class MediaProductionPipeline:
    """Deterministic Production Plane pipeline transforming ProductionPackageV1 into verified MP4."""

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
        platform_git_sha: str = "devlocal",
    ) -> None:
        self._tts = tts
        self._aligner = aligner
        self._visuals = visuals
        self._bgm = bgm
        self._storage = storage
        self._planner = planner or ScenePlanner()
        self._audio_mixer = audio_mixer or FFmpegAudioMixer()
        self._renderer = renderer or FFmpegRenderer()
        self._qa_gate = qa_gate or TechnicalQAGate()
        self._platform_git_sha = platform_git_sha.strip() or "devlocal"

    def _upload_content_addressed(
        self,
        *,
        workspace_id: uuid.UUID,
        local_path: Path,
        artifact_type: str,
        extension: str,
        content_type: str,
    ) -> ArtifactRef:
        sha256_hash = _sha256_file(local_path)
        key = build_content_addressed_key(
            workspace_id=workspace_id,
            artifact_type=artifact_type,
            sha256_hash=sha256_hash,
            extension=extension,
        )
        return self._storage.upload_file_verified(
            local_path,
            key,
            content_type=content_type,
            immutable=True,
        )

    def produce_package(
        self,
        *,
        package: ProductionPackageV1,
        production_run_id: uuid.UUID,
        work_dir: Path,
        prefer_qsv: bool = True,
    ) -> ProductionResult:
        """Execute all deterministic stages, verify QA, upload immutable artifacts & manifest."""
        work_dir.mkdir(parents=True, exist_ok=True)
        resolved_work = work_dir.resolve()
        ws_id = package.workspace_id

        with bind_log_context(workspace_id=ws_id, production_run_id=production_run_id):
            logger.info(
                "production_pipeline_started",
                source_reference_id=package.source_reference_id,
                scene_count=len(package.scenes),
            )

            # 1. Plan scenes deterministically
            plan = self._planner.plan(package)

            manifest_inputs: list[AssetInputRecord] = []
            uploaded_refs: list[ArtifactRef] = []

            # 2. Synthesize per-scene TTS WAVs & word-level forced alignments
            scene_wav_paths: list[Path] = []
            voice_durations: list[float] = []
            scene_word_timings: list[tuple[WordTiming, ...]] = []

            for scene in plan.scenes:
                wav_path = safe_resolve_path(
                    resolved_work, f"tts/scene_{scene.scene_index:02d}.wav"
                )
                tts_res = self._tts.synthesize(
                    text=scene.narration_text,
                    voice_id=plan.voice_id,
                    output_path=wav_path,
                )
                scene_wav_paths.append(tts_res.audio_path)
                voice_durations.append(tts_res.duration_sec)

                tts_ref = self._upload_content_addressed(
                    workspace_id=ws_id,
                    local_path=tts_res.audio_path,
                    artifact_type="voice_tts",
                    extension="wav",
                    content_type="audio/wav",
                )
                uploaded_refs.append(tts_ref)
                manifest_inputs.append(
                    AssetInputRecord(
                        role="voice_tts",
                        artifact_id=uuid.uuid4(),
                        object_key=tts_ref.object_key,
                        sha256_hash=tts_ref.sha256_hash,
                        source_provider=tts_res.source_provider,
                        model_id=tts_res.model_id,
                        model_version=tts_res.model_version,
                        params_hash=tts_res.params_hash,
                    )
                )

                align_path = safe_resolve_path(
                    resolved_work, f"align/scene_{scene.scene_index:02d}.json"
                )
                align_res = self._aligner.align(
                    audio_path=tts_res.audio_path,
                    transcript_text=scene.narration_text,
                    output_json_path=align_path,
                )
                scene_word_timings.append(align_res.words)

                align_ref = self._upload_content_addressed(
                    workspace_id=ws_id,
                    local_path=align_res.transcript_path,
                    artifact_type="word_alignment",
                    extension="json",
                    content_type="application/json",
                )
                uploaded_refs.append(align_ref)
                manifest_inputs.append(
                    AssetInputRecord(
                        role="word_alignment",
                        artifact_id=uuid.uuid4(),
                        object_key=align_ref.object_key,
                        sha256_hash=align_ref.sha256_hash,
                        source_provider=align_res.source_provider,
                        model_id=align_res.model_id,
                        model_version=align_res.model_version,
                        params_hash=align_res.params_hash,
                    )
                )

            # 3. Compute exact drift-free timings & assemble padded master voice WAV
            slot_durations, clip_durations, eff_transitions, xfade_offsets = (
                resolve_scene_timings(plan, voice_durations)
            )
            voice_master_path = safe_resolve_path(resolved_work, "audio/voice_master.wav")
            _, total_audio_dur = build_padded_voice_track(
                scene_wav_paths=scene_wav_paths,
                slot_durations_sec=slot_durations,
                output_path=voice_master_path,
            )

            # Shift per-scene word timestamps onto the global timeline & compile .ass subtitles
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
            ass_ref = self._upload_content_addressed(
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
                    artifact_id=uuid.uuid4(),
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

            # 4. Generate scene visuals
            scene_image_paths: list[Path] = []
            for scene in plan.scenes:
                img_path = safe_resolve_path(
                    resolved_work, f"visuals/scene_{scene.scene_index:02d}.png"
                )
                vis_res = self._visuals.generate_scene_visual(
                    scene_index=scene.scene_index,
                    visual_prompt=scene.visual_prompt,
                    width=plan.width,
                    height=plan.height,
                    output_path=img_path,
                )
                scene_image_paths.append(vis_res.image_path)

                vis_ref = self._upload_content_addressed(
                    workspace_id=ws_id,
                    local_path=vis_res.image_path,
                    artifact_type="scene_visual",
                    extension="png",
                    content_type="image/png",
                )
                uploaded_refs.append(vis_ref)
                manifest_inputs.append(
                    AssetInputRecord(
                        role="scene_visual",
                        artifact_id=uuid.uuid4(),
                        object_key=vis_ref.object_key,
                        sha256_hash=vis_ref.sha256_hash,
                        source_provider=vis_res.source_provider,
                        model_id=vis_res.model_id,
                        model_version=vis_res.model_version,
                        params_hash=vis_res.params_hash,
                    )
                )

            # 5. Generate BGM & execute two-pass -14 LUFS sidechain audio mix
            bgm_path = safe_resolve_path(resolved_work, "audio/bgm_raw.wav")
            bgm_res = self._bgm.generate_bgm(
                mood=plan.bgm_mood,
                duration_sec=total_audio_dur + 1.0,
                output_path=bgm_path,
            )
            bgm_ref = self._upload_content_addressed(
                workspace_id=ws_id,
                local_path=bgm_res.audio_path,
                artifact_type="bgm",
                extension="wav",
                content_type="audio/wav",
            )
            uploaded_refs.append(bgm_ref)
            manifest_inputs.append(
                AssetInputRecord(
                    role="bgm",
                    artifact_id=uuid.uuid4(),
                    object_key=bgm_ref.object_key,
                    sha256_hash=bgm_ref.sha256_hash,
                    source_provider=bgm_res.source_provider,
                    model_id=bgm_res.model_id,
                    model_version=bgm_res.model_version,
                    params_hash=bgm_res.params_hash,
                )
            )

            mixed_audio_path = safe_resolve_path(resolved_work, "audio/mixed_master.wav")
            self._audio_mixer.mix_two_pass_lufs(
                voice_wav=voice_master_path,
                bgm_wav=bgm_res.audio_path,
                duration_sec=total_audio_dur,
                target_lufs=plan.target_lufs,
                output_wav=mixed_audio_path,
            )

            # 6. Render final 9:16 MP4 (h264_qsv primary -> libx264 fallback)
            final_mp4_path = safe_resolve_path(resolved_work, "output/final_short.mp4")
            render_res = self._renderer.render(
                plan=plan,
                scene_image_paths=scene_image_paths,
                clip_durations=clip_durations,
                transition_durations=eff_transitions,
                xfade_offsets=xfade_offsets,
                mixed_audio_path=mixed_audio_path,
                ass_subtitle_path=ass_path,
                work_dir=resolved_work,
                output_mp4_path=final_mp4_path,
                prefer_qsv=prefer_qsv,
            )

            # 7. Run automated Technical QA Gate (fail-closed)
            qa_report = self._qa_gate.inspect(
                video_path=render_res.video_path,
                expected_width=plan.width,
                expected_height=plan.height,
                expected_fps=plan.fps,
                target_lufs=plan.target_lufs,
                strict=True,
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
            qa_report_ref = self._upload_content_addressed(
                workspace_id=ws_id,
                local_path=qa_report_path,
                artifact_type="qa_report",
                extension="json",
                content_type="application/json",
            )

            # 8. Upload final MP4 and emit verified AssetManifestV1
            final_video_ref = self._upload_content_addressed(
                workspace_id=ws_id,
                local_path=render_res.video_path,
                artifact_type="final_video",
                extension="mp4",
                content_type="video/mp4",
            )
            final_video_artifact_id = uuid.uuid4()
            manifest = AssetManifestV1(
                workspace_id=ws_id,
                production_run_id=production_run_id,
                platform_git_sha=self._platform_git_sha,
                production_package_sha256=plan.production_package_sha256,
                inputs=tuple(manifest_inputs),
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
            manifest_path = safe_resolve_path(resolved_work, "output/asset_manifest_v1.json")
            manifest_path.write_text(
                json.dumps(
                    manifest.model_dump(mode="json"),
                    sort_keys=True,
                    indent=2,
                    ensure_ascii=True,
                ),
                encoding="utf-8",
            )
            manifest_ref = self._upload_content_addressed(
                workspace_id=ws_id,
                local_path=manifest_path,
                artifact_type="asset_manifest",
                extension="json",
                content_type="application/json",
            )
            manifest_sha = manifest.canonical_sha256()

            logger.info(
                "production_pipeline_completed",
                video_encoder=render_res.video_encoder,
                final_video_sha256=final_video_ref.sha256_hash,
                manifest_sha256=manifest_sha,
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
                manifest=manifest,
                manifest_sha256=manifest_sha,
                qa_report=qa_report,
                qa_report_sha256=qa_report_ref.sha256_hash,
                render_result=render_res,
                uploaded_input_refs=tuple(uploaded_refs),
            )
