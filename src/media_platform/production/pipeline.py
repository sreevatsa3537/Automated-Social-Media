"""End-to-end deterministic Phase 4 media production pipeline (ProductionPackageV1 & V2)."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import re
import uuid
from collections.abc import Sequence
from decimal import Decimal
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
from media_platform.contracts.shot_plan import ShotPlan
from media_platform.contracts.visual_qa import (
    BatchVisualQAReport,
    ShotVisualQAResult,
    build_batch_visual_qa_report,
)
from media_platform.core.config import safe_resolve_path
from media_platform.core.constants import MAX_FILM_DURATION_FLOAT
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import bind_log_context, get_logger
from media_platform.ports.checkpoint import ProductionCheckpointPort
from media_platform.ports.media import (
    AlignmentResult,
    BGMAudioResult,
    BGMProviderPort,
    ConfigurableTTSProviderPort,
    ForcedAlignmentPort,
    SceneVisualPromptSpec,
    SceneVisualResult,
    ShotPlanVisualQAReviewerPort,
    SpeechSynthesisResult,
    TTSProviderPort,
    VisualGeneratorPort,
    VisualMediaType,
    VisualReferenceCandidate,
    VisualReferenceResolverPort,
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
from media_platform.production.checkpoints import (
    compute_alignment_fingerprint,
    compute_audio_mix_fingerprint,
    compute_bgm_fingerprint,
    compute_final_render_fingerprint,
    compute_tts_fingerprint,
    compute_visual_fingerprint,
    compute_visual_qa_fingerprint,
    extract_aligner_identity,
    extract_bgm_provider_identity,
    extract_renderer_identity,
    extract_tts_provider_identity,
    extract_visual_provider_identity,
    extract_visual_qa_reviewer_identity,
)
from media_platform.production.planner import ScenePlanner, resolve_scene_timings
from media_platform.production.policy import DEFAULT_DURATION_POLICY, ProductionDurationPolicy
from media_platform.production.qa import TechnicalQAGate
from media_platform.production.reference_selector import (
    build_scene_reference_candidate,
    build_scene_visual_provenance_metadata,
    select_compatible_visual_reference,
)
from media_platform.production.renderer import FFmpegRenderer, detect_ffmpeg_version
from media_platform.production.schemas import (
    AudioMixResult,
    LoudnessStats,
    PlannedScene,
    ProductionResult,
    RenderResult,
    SceneBuildPlan,
)
from media_platform.production.subtitles import compile_ass_subtitles
from media_platform.production.visual_validation import (
    VisualAssetValidator,
    generate_visual_contact_sheet,
    run_visual_semantic_audit,
)

logger = get_logger(__name__)

_CHUNK_SIZE = 1024 * 1024
MAX_VISUAL_REGENERATIONS_PER_SCENE = 2
_ZERO_USD = Decimal("0.000000")
_SOURCE_REF_RE = re.compile(r"^(?P<slug>[^:]+):ep-(?P<ep>\d+)$", re.IGNORECASE)


def _parse_series_and_episode(source_reference_id: str) -> tuple[str, int | None]:
    match = _SOURCE_REF_RE.match(source_reference_id.strip())
    if not match:
        return "", None
    return match.group("slug"), int(match.group("ep"))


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


def _append_visual_qa_correction(base_prompt: str, corrections: Sequence[str]) -> str:
    """Append reviewer corrective instructions without mutating the immutable ShotPlan."""
    cleaned = [c.strip() for c in corrections if c.strip()]
    if not cleaned:
        return base_prompt
    correction_block = " Visual QA Correction (preserve approved ShotPlan): " + "; ".join(cleaned)
    return f"{base_prompt.strip()}{correction_block}"[:4000]


def _build_unverified_shot_qa_result(
    *,
    visual: SceneVisualResult,
    shot_plan: ShotPlan,
    reason: str,
) -> ShotVisualQAResult:
    return ShotVisualQAResult(
        scene_index=visual.scene_index,
        shot_id=shot_plan.shot_id,
        shot_plan_sha256=shot_plan.canonical_sha256(),
        visual_sha256=visual.sha256_hash.lower(),
        reviewer_provider="none",
        model_id="unconfigured",
        status="UNVERIFIED",
        confidence=None,
        checks=(),
        summary=reason[:800],
        corrective_instructions=(),
        regeneration_attempts=0,
        human_review_required=True,
    )


def _extract_bucket_from_uri(storage_uri: str) -> str:
    uri = storage_uri.strip()
    for prefix in ("s3://", "local://"):
        if uri.startswith(prefix):
            bucket = uri[len(prefix) :].split("/", 1)[0].strip()
            if bucket:
                return bucket
    return "media-artifacts"


def _artifact_ref_from_checkpoint(rec: Any, *, content_type: str) -> ArtifactRef:
    return ArtifactRef(
        bucket=_extract_bucket_from_uri(str(rec.storage_uri)),
        object_key=rec.object_key,
        storage_uri=rec.storage_uri,
        sha256_hash=rec.sha256_hash,
        byte_size=rec.byte_size,
        content_type=content_type,
    )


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
        shot_plan_qa_reviewer: ShotPlanVisualQAReviewerPort | None = None,
        reference_resolver: VisualReferenceResolverPort | None = None,
        checkpoint_store: ProductionCheckpointPort | None = None,
        max_visual_regenerations: int = MAX_VISUAL_REGENERATIONS_PER_SCENE,
        allow_placeholder_visuals: bool = False,
        require_video_visuals: bool = False,
        continuous_narration_fallback: bool = False,
        platform_git_sha: str = "devlocal",
    ) -> None:
        if max_visual_regenerations < 0 or max_visual_regenerations > MAX_VISUAL_REGENERATIONS_PER_SCENE:
            msg = (
                f"max_visual_regenerations must be in 0..{MAX_VISUAL_REGENERATIONS_PER_SCENE}, "
                f"got {max_visual_regenerations}."
            )
            raise ValueError(msg)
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
        self._shot_plan_qa_reviewer = shot_plan_qa_reviewer
        self._reference_resolver = reference_resolver
        self._checkpoint_store = checkpoint_store
        self._max_visual_regenerations = max_visual_regenerations
        self._visual_validator = visual_validator or VisualAssetValidator(
            allow_placeholder_visuals=allow_placeholder_visuals,
            require_video_footage=require_video_visuals,
        )
        self._platform_git_sha = platform_git_sha.strip() or "devlocal"

    @property
    def duration_policy(self) -> ProductionDurationPolicy:
        return self._duration_policy

    @property
    def shot_plan_qa_reviewer(self) -> ShotPlanVisualQAReviewerPort | None:
        return self._shot_plan_qa_reviewer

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

    def _generate_and_review_scene_visual(
        self,
        *,
        plan: SceneBuildPlan,
        scene: PlannedScene,
        clip_dur: float,
        resolved_work: Path,
        ws_id: uuid.UUID,
        production_run_id: uuid.UUID,
        prior_scene_paths: Sequence[Path],
        supports_ref_img: bool,
        cancellation_token: CancellationToken | None,
        reference_candidates: Sequence[VisualReferenceCandidate] = (),
        series_slug: str = "",
        episode_number: int | None = None,
    ) -> tuple[
        SceneVisualResult,
        SceneVisualPromptSpec,
        ShotVisualQAResult | None,
        int,
        int,
        int,
        int,
        Decimal,
    ]:
        """Generate one scene visual with checkpoint reuse, compatible references & bounded QA."""
        _ = prior_scene_paths
        continuity_ctx = encode_scene_continuity_context(
            visual_continuity=plan.visual_continuity,
            scene_continuity=scene.continuity,
        )
        base_prompt = scene.visual_prompt
        base_spec = build_scene_visual_prompt(
            scene_index=scene.scene_index,
            visual_prompt=base_prompt,
            narration_text=scene.narration_text,
            camera_motion=scene.camera_motion,
            target_duration_sec=clip_dur,
            scene_context=continuity_ctx,
        )

        ref_decision = select_compatible_visual_reference(
            target_scene=scene,
            candidates=reference_candidates,
            adapter_supports_reference=supports_ref_img,
            visual_continuity=plan.visual_continuity,
        )
        ref_candidate = (
            ref_decision.selected.image_path if ref_decision.selected is not None else None
        )
        ref_shas = (
            (ref_decision.selected.sha256_hash,) if ref_decision.selected is not None else ()
        )
        if reference_candidates:
            logger.info(
                "visual_reference_selection",
                scene_index=scene.scene_index,
                selected_ref_id=(
                    ref_decision.selected.reference_id if ref_decision.selected else None
                ),
                reason=ref_decision.reason,
                rejected_count=len(ref_decision.rejected_candidates),
            )

        shot_plan_sha = scene.shot_plan.canonical_sha256() if scene.shot_plan is not None else ""
        vis_identity = extract_visual_provider_identity(self._visuals)
        vis_fp = compute_visual_fingerprint(
            compiled_prompt=base_prompt,
            shot_plan_sha256=shot_plan_sha,
            reference_image_sha256s=ref_shas,
            provider_name=type(self._visuals).__name__,
            provider_identity=vis_identity,
            width=plan.width,
            height=plan.height,
            target_duration_sec=clip_dur,
            camera_motion=scene.camera_motion,
            extra_params={"series_visual_seed": base_spec.series_visual_seed},
        )

        # Legacy V1 / V2-without-ShotPlan path: checkpoint restore or single generation
        if scene.shot_plan is None:
            _check_cancel(cancellation_token, f"visual_scene_{scene.scene_index}")
            requested_out = safe_resolve_path(
                resolved_work, f"visuals/scene_{scene.scene_index:02d}.png"
            )
            if self._checkpoint_store is not None:
                restored_vis = self._checkpoint_store.restore_checkpoint(
                    workspace_id=ws_id,
                    production_run_id=production_run_id,
                    stage="scene_visual",
                    step_fingerprint=vis_fp,
                    expected_artifact_type="scene_visual",
                    destination_path=requested_out,
                    require_qa_verified=False,
                )
                if restored_vis is not None:
                    meta = restored_vis.record.metadata
                    vis_res = SceneVisualResult(
                        scene_index=scene.scene_index,
                        image_path=restored_vis.local_path,
                        media_type=meta.get("media_type", "image"),
                        width=int(meta.get("width", plan.width)),
                        height=int(meta.get("height", plan.height)),
                        duration_sec=meta.get("duration_sec"),
                        fps=meta.get("fps"),
                        sha256_hash=restored_vis.record.sha256_hash,
                        source_provider=str(meta.get("source_provider", "checkpoint")),
                        model_id=str(meta.get("model_id", "checkpoint")),
                        model_version=str(meta.get("model_version", "1.0")),
                        params_hash=str(meta.get("params_hash", vis_fp)),
                        prompt_used=base_prompt,
                        provider_asset_id=str(meta.get("provider_asset_id", "")),
                        is_placeholder=bool(meta.get("is_placeholder", False)),
                    )
                    logger.info(
                        "checkpoint_reused",
                        stage="scene_visual",
                        scene_index=scene.scene_index,
                        sha256=vis_res.sha256_hash[:12],
                    )
                    return vis_res, base_spec, None, 0, 0, 0, 0, _ZERO_USD

            gen_kwargs: dict[str, Any] = {
                "scene_index": scene.scene_index,
                "visual_prompt": base_prompt,
                "width": plan.width,
                "height": plan.height,
                "output_path": requested_out,
                "narration_text": scene.narration_text,
                "camera_motion": scene.camera_motion,
                "target_duration_sec": clip_dur,
                "scene_context": continuity_ctx,
            }
            if ref_candidate is not None:
                gen_kwargs["reference_image_path"] = ref_candidate
            vis_res = self._visuals.generate_scene_visual(**gen_kwargs)
            _check_cancel(cancellation_token, f"visual_post_scene_{scene.scene_index}")

            if self._checkpoint_store is not None:
                self._visual_validator.validate_scene_assets(
                    visual_results=[vis_res],
                    prompt_specs=[base_spec],
                    cancellation_token=cancellation_token,
                    strict=True,
                )
                ext = vis_res.asset_path.suffix.lstrip(".").lower() or (
                    "mp4" if vis_res.media_type == "video" else "png"
                )
                ctype = "video/mp4" if vis_res.media_type == "video" else "image/png"
                vis_ref = self._upload_content_addressed_verified(
                    workspace_id=ws_id,
                    local_path=vis_res.asset_path,
                    artifact_type="scene_visual",
                    extension=ext,
                    content_type=ctype,
                    expected_dto_sha256=vis_res.sha256_hash,
                )
                prov_meta = build_scene_visual_provenance_metadata(
                    scene=scene,
                    visual=vis_res,
                    visual_continuity=plan.visual_continuity,
                    series_slug=series_slug,
                    episode_number=episode_number,
                    object_key=vis_ref.object_key,
                )
                self._checkpoint_store.save_checkpoint(
                    workspace_id=ws_id,
                    production_run_id=production_run_id,
                    stage="scene_visual",
                    step_fingerprint=vis_fp,
                    artifact_id=derive_deterministic_artifact_id(
                        workspace_id=ws_id,
                        production_run_id=production_run_id,
                        role="scene_visual",
                        slot=f"ckpt_{vis_fp[:16]}",
                        sha256_hash=vis_ref.sha256_hash,
                    ),
                    artifact_type="scene_visual",
                    artifact_ref=vis_ref,
                    metadata={
                        **prov_meta,
                        "media_type": vis_res.media_type,
                        "width": vis_res.width,
                        "height": vis_res.height,
                        "duration_sec": vis_res.duration_sec,
                        "fps": vis_res.fps,
                        "source_provider": vis_res.source_provider,
                        "model_id": vis_res.model_id,
                        "model_version": vis_res.model_version,
                        "params_hash": vis_res.params_hash,
                        "provider_asset_id": vis_res.provider_asset_id,
                        "is_placeholder": vis_res.is_placeholder,
                    },
                    qa_verified=True,
                )
            return vis_res, base_spec, None, 0, 0, 0, 0, _ZERO_USD

        shot_plan = scene.shot_plan
        expected_plan_sha = shot_plan.canonical_sha256()
        reviewer_identity = (
            extract_visual_qa_reviewer_identity(self._shot_plan_qa_reviewer)
            if self._shot_plan_qa_reviewer is not None
            else {}
        )

        # ShotPlan checkpoint reuse: ONLY reuse visual & QA checkpoints that passed QA
        if self._checkpoint_store is not None and self._shot_plan_qa_reviewer is not None:
            requested_out = safe_resolve_path(
                resolved_work, f"visuals/scene_{scene.scene_index:02d}.png"
            )
            restored_vis = self._checkpoint_store.restore_checkpoint(
                workspace_id=ws_id,
                production_run_id=production_run_id,
                stage="scene_visual",
                step_fingerprint=vis_fp,
                expected_artifact_type="scene_visual",
                destination_path=requested_out,
                require_qa_verified=True,
            )
            if restored_vis is not None:
                reviewer_prof = str(
                    getattr(self._shot_plan_qa_reviewer, "profile_name", "default")
                )
                vqa_fp = compute_visual_qa_fingerprint(
                    visual_sha256=restored_vis.record.sha256_hash,
                    shot_plan_sha256=expected_plan_sha,
                    narration_text=scene.narration_text,
                    reviewer_provider=type(self._shot_plan_qa_reviewer).__name__,
                    reviewer_profile=reviewer_prof,
                    reviewer_identity=reviewer_identity,
                )
                qa_dest = safe_resolve_path(
                    resolved_work, f"visuals/scene_{scene.scene_index:02d}_vqa.json"
                )
                restored_qa = self._checkpoint_store.restore_checkpoint(
                    workspace_id=ws_id,
                    production_run_id=production_run_id,
                    stage="visual_qa",
                    step_fingerprint=vqa_fp,
                    expected_artifact_type="visual_qa_report",
                    destination_path=qa_dest,
                    require_qa_verified=True,
                )
                if restored_qa is not None:
                    parsed_qa = ShotVisualQAResult.model_validate_json(
                        restored_qa.local_path.read_text(encoding="utf-8")
                    )
                    if (
                        parsed_qa.status == "PASS"
                        and parsed_qa.shot_plan_sha256 == expected_plan_sha
                        and parsed_qa.visual_sha256 == restored_vis.record.sha256_hash
                    ):
                        meta = restored_vis.record.metadata
                        vis_res = SceneVisualResult(
                            scene_index=scene.scene_index,
                            image_path=restored_vis.local_path,
                            media_type=meta.get("media_type", "image"),
                            width=int(meta.get("width", plan.width)),
                            height=int(meta.get("height", plan.height)),
                            duration_sec=meta.get("duration_sec"),
                            fps=meta.get("fps"),
                            sha256_hash=restored_vis.record.sha256_hash,
                            source_provider=str(meta.get("source_provider", "checkpoint")),
                            model_id=str(meta.get("model_id", "checkpoint")),
                            model_version=str(meta.get("model_version", "1.0")),
                            params_hash=str(meta.get("params_hash", vis_fp)),
                            prompt_used=base_prompt,
                            provider_asset_id=str(meta.get("provider_asset_id", "")),
                            is_placeholder=bool(meta.get("is_placeholder", False)),
                        )
                        logger.info(
                            "checkpoint_reused",
                            stage="scene_visual+visual_qa",
                            scene_index=scene.scene_index,
                            sha256=vis_res.sha256_hash[:12],
                        )
                        return vis_res, base_spec, parsed_qa, 0, 0, 0, 0, _ZERO_USD

        current_prompt = base_prompt
        reviewer_requests = 0
        total_in = 0
        total_out = 0
        total_ms = 0
        total_cost = _ZERO_USD
        last_qa: ShotVisualQAResult | None = None

        for attempt in range(self._max_visual_regenerations + 1):
            _check_cancel(cancellation_token, f"visual_scene_{scene.scene_index}_try_{attempt}")
            out_rel = (
                f"visuals/scene_{scene.scene_index:02d}.png"
                if attempt == 0
                else f"visuals/scene_{scene.scene_index:02d}_regen_{attempt}.png"
            )
            requested_out = safe_resolve_path(resolved_work, out_rel)
            gen_kwargs = {
                "scene_index": scene.scene_index,
                "visual_prompt": current_prompt,
                "width": plan.width,
                "height": plan.height,
                "output_path": requested_out,
                "narration_text": scene.narration_text,
                "camera_motion": scene.camera_motion,
                "target_duration_sec": clip_dur,
                "scene_context": continuity_ctx,
            }
            if ref_candidate is not None:
                gen_kwargs["reference_image_path"] = ref_candidate

            vis_res = self._visuals.generate_scene_visual(**gen_kwargs)
            _check_cancel(
                cancellation_token, f"visual_post_scene_{scene.scene_index}_try_{attempt}"
            )

            if not vis_res.asset_path.is_file():
                msg = f"Visual adapter did not produce file for scene {scene.scene_index}."
                raise ValidationGateError(msg)
            actual_sha = _sha256_file(vis_res.asset_path)
            if not hmac.compare_digest(actual_sha, vis_res.sha256_hash.lower()):
                msg = f"Visual SHA-256 mismatch for scene {scene.scene_index} before Visual QA."
                raise SecurityViolationError(msg)

            self._visual_validator.validate_scene_assets(
                visual_results=[vis_res],
                prompt_specs=[base_spec],
                cancellation_token=cancellation_token,
                strict=True,
            )

            if self._shot_plan_qa_reviewer is None:
                unverified = _build_unverified_shot_qa_result(
                    visual=vis_res,
                    shot_plan=shot_plan,
                    reason=(
                        "No multimodal ShotPlan visual QA reviewer configured; "
                        "visual is UNVERIFIED and requires human contact-sheet review."
                    ),
                )
                return vis_res, base_spec, unverified, 0, 0, 0, 0, _ZERO_USD

            _check_cancel(cancellation_token, f"visual_qa_scene_{scene.scene_index}_try_{attempt}")
            qa_res = self._shot_plan_qa_reviewer.review_shot_visual(
                visual=vis_res,
                shot_plan=shot_plan,
                narration_text=scene.narration_text,
                workspace_id=ws_id,
                production_run_id=production_run_id,
                continuity_summary=continuity_ctx[:600],
                cancellation_check=cancellation_token,
            )
            reviewer_requests += 1
            total_in += qa_res.input_tokens
            total_out += qa_res.output_tokens
            total_ms += qa_res.latency_ms
            total_cost += qa_res.cost_usd

            if (
                qa_res.shot_plan_sha256 != expected_plan_sha
                or qa_res.visual_sha256 != actual_sha
            ):
                msg = (
                    f"Visual QA result hash binding mismatch for scene {scene.scene_index} "
                    "(shot_plan_sha256 or visual_sha256 disagrees with reviewed artifacts)."
                )
                raise SecurityViolationError(msg)

            recorded_qa = qa_res.model_copy(update={"regeneration_attempts": attempt})
            last_qa = recorded_qa

            if recorded_qa.status in {"PASS", "NEEDS_HUMAN_REVIEW", "UNVERIFIED"}:
                if self._checkpoint_store is not None and recorded_qa.status == "PASS":
                    ext = vis_res.asset_path.suffix.lstrip(".").lower() or (
                        "mp4" if vis_res.media_type == "video" else "png"
                    )
                    ctype = "video/mp4" if vis_res.media_type == "video" else "image/png"
                    vis_ref = self._upload_content_addressed_verified(
                        workspace_id=ws_id,
                        local_path=vis_res.asset_path,
                        artifact_type="scene_visual",
                        extension=ext,
                        content_type=ctype,
                        expected_dto_sha256=vis_res.sha256_hash,
                    )
                    prov_meta = build_scene_visual_provenance_metadata(
                        scene=scene,
                        visual=vis_res,
                        visual_continuity=plan.visual_continuity,
                        series_slug=series_slug,
                        episode_number=episode_number,
                        object_key=vis_ref.object_key,
                    )
                    self._checkpoint_store.save_checkpoint(
                        workspace_id=ws_id,
                        production_run_id=production_run_id,
                        stage="scene_visual",
                        step_fingerprint=vis_fp,
                        artifact_id=derive_deterministic_artifact_id(
                            workspace_id=ws_id,
                            production_run_id=production_run_id,
                            role="scene_visual",
                            slot=f"ckpt_{vis_fp[:16]}",
                            sha256_hash=vis_ref.sha256_hash,
                        ),
                        artifact_type="scene_visual",
                        artifact_ref=vis_ref,
                        metadata={
                            **prov_meta,
                            "media_type": vis_res.media_type,
                            "width": vis_res.width,
                            "height": vis_res.height,
                            "duration_sec": vis_res.duration_sec,
                            "fps": vis_res.fps,
                            "source_provider": vis_res.source_provider,
                            "model_id": vis_res.model_id,
                            "model_version": vis_res.model_version,
                            "params_hash": vis_res.params_hash,
                            "provider_asset_id": vis_res.provider_asset_id,
                            "is_placeholder": vis_res.is_placeholder,
                        },
                        qa_verified=True,
                    )

                    reviewer_prof = str(
                        getattr(self._shot_plan_qa_reviewer, "profile_name", "default")
                    )
                    vqa_fp = compute_visual_qa_fingerprint(
                        visual_sha256=vis_ref.sha256_hash,
                        shot_plan_sha256=expected_plan_sha,
                        narration_text=scene.narration_text,
                        reviewer_provider=type(self._shot_plan_qa_reviewer).__name__,
                        reviewer_profile=reviewer_prof,
                        reviewer_identity=reviewer_identity,
                    )
                    qa_path = safe_resolve_path(
                        resolved_work, f"visuals/scene_{scene.scene_index:02d}_vqa.json"
                    )
                    qa_path.parent.mkdir(parents=True, exist_ok=True)
                    qa_path.write_text(
                        json.dumps(
                            recorded_qa.model_dump(mode="json"),
                            sort_keys=True,
                            indent=2,
                            ensure_ascii=True,
                        ),
                        encoding="utf-8",
                    )
                    qa_ref = self._upload_content_addressed_verified(
                        workspace_id=ws_id,
                        local_path=qa_path,
                        artifact_type="visual_qa_report",
                        extension="json",
                        content_type="application/json",
                    )
                    self._checkpoint_store.save_checkpoint(
                        workspace_id=ws_id,
                        production_run_id=production_run_id,
                        stage="visual_qa",
                        step_fingerprint=vqa_fp,
                        artifact_id=derive_deterministic_artifact_id(
                            workspace_id=ws_id,
                            production_run_id=production_run_id,
                            role="visual_qa_report",
                            slot=f"ckpt_{vqa_fp[:16]}",
                            sha256_hash=qa_ref.sha256_hash,
                        ),
                        artifact_type="visual_qa_report",
                        artifact_ref=qa_ref,
                        metadata={
                            "scene_index": scene.scene_index,
                            "shot_id": shot_plan.shot_id,
                            "status": recorded_qa.status,
                        },
                        qa_verified=True,
                    )

                return (
                    vis_res,
                    base_spec,
                    recorded_qa,
                    reviewer_requests,
                    total_in,
                    total_out,
                    total_ms,
                    total_cost,
                )

            if attempt < self._max_visual_regenerations:
                logger.warning(
                    "visual_qa_scene_failed_regenerating",
                    scene_index=scene.scene_index,
                    shot_id=shot_plan.shot_id,
                    attempt=attempt + 1,
                    max_regenerations=self._max_visual_regenerations,
                    corrections=list(recorded_qa.corrective_instructions),
                )
                current_prompt = _append_visual_qa_correction(
                    base_prompt,
                    recorded_qa.corrective_instructions or (recorded_qa.summary,),
                )
                continue

        summary_msg = last_qa.summary if last_qa is not None else "Visual QA failed."
        msg = (
            f"Scene {scene.scene_index} ({shot_plan.shot_id}) failed multimodal Visual QA "
            f"after {self._max_visual_regenerations + 1} attempt(s): {summary_msg}"
        )
        raise ValidationGateError(
            msg,
            context={
                "scene_index": scene.scene_index,
                "shot_id": shot_plan.shot_id,
                "attempts": self._max_visual_regenerations + 1,
                "status": "FAIL",
                "failed_checks": [
                    c.check_id
                    for c in (last_qa.checks if last_qa is not None else ())
                    if c.status == "FAIL"
                ],
            },
        )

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
        """Execute all deterministic stages with continuity locks, checkpoints, QA & manifest."""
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

            plan = self._planner.plan(package, destination=destination)
            self._duration_policy.validate_preflight(plan, destination=destination)

            manifest_inputs: list[AssetInputRecord] = []
            uploaded_refs: list[ArtifactRef] = []

            # 2. Synthesize narration (per-scene with checkpoints, or single-pass fallback)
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
                tts_provider_name = type(self._tts).__name__
                tts_identity = extract_tts_provider_identity(self._tts)
                aligner_name = type(self._aligner).__name__
                aligner_identity = extract_aligner_identity(self._aligner)
                for scene, voice_cfg in zip(plan.scenes, scene_voice_configs, strict=True):
                    _check_cancel(cancellation_token, f"tts_scene_{scene.scene_index}")
                    wav_path = safe_resolve_path(
                        resolved_work, f"tts/scene_{scene.scene_index:02d}.wav"
                    )
                    eff_vid = (
                        voice_cfg.voice_profile_id if voice_cfg is not None else plan.voice_id
                    )
                    tts_fp = compute_tts_fingerprint(
                        narration_text=scene.narration_text,
                        voice_id=eff_vid,
                        voice_config=voice_cfg,
                        provider_name=tts_provider_name,
                        provider_identity=tts_identity,
                    )
                    restored_tts = (
                        self._checkpoint_store.restore_checkpoint(
                            workspace_id=ws_id,
                            production_run_id=production_run_id,
                            stage="tts",
                            step_fingerprint=tts_fp,
                            expected_artifact_type="voice_tts",
                            destination_path=wav_path,
                        )
                        if self._checkpoint_store is not None
                        else None
                    )
                    if restored_tts is not None:
                        tmeta = restored_tts.record.metadata
                        tts_res = SpeechSynthesisResult(
                            audio_path=restored_tts.local_path,
                            duration_sec=float(tmeta["duration_sec"]),
                            sample_rate_hz=int(tmeta.get("sample_rate_hz", 48_000)),
                            sha256_hash=restored_tts.record.sha256_hash,
                            source_provider=str(tmeta.get("source_provider", tts_provider_name)),
                            model_id=str(tmeta.get("model_id", "checkpoint")),
                            model_version=str(tmeta.get("model_version", "1.0")),
                            params_hash=str(tmeta.get("params_hash", tts_fp)),
                            voice_profile_id=tmeta.get("voice_profile_id"),
                        )
                        tts_ref = _artifact_ref_from_checkpoint(
                            restored_tts.record, content_type="audio/wav"
                        )
                        logger.info(
                            "checkpoint_reused",
                            stage="tts",
                            scene_index=scene.scene_index,
                            sha256=tts_res.sha256_hash[:12],
                        )
                    else:
                        tts_res = self._synthesize_with_resolved_voice(
                            text=scene.narration_text,
                            fallback_voice_id=plan.voice_id,
                            voice_config=voice_cfg,
                            output_path=wav_path,
                        )
                        _check_cancel(cancellation_token, f"tts_post_scene_{scene.scene_index}")
                        tts_ref = self._upload_content_addressed_verified(
                            workspace_id=ws_id,
                            local_path=tts_res.audio_path,
                            artifact_type="voice_tts",
                            extension="wav",
                            content_type="audio/wav",
                            expected_dto_sha256=tts_res.sha256_hash,
                        )
                        if self._checkpoint_store is not None:
                            self._checkpoint_store.save_checkpoint(
                                workspace_id=ws_id,
                                production_run_id=production_run_id,
                                stage="tts",
                                step_fingerprint=tts_fp,
                                artifact_id=derive_deterministic_artifact_id(
                                    workspace_id=ws_id,
                                    production_run_id=production_run_id,
                                    role="voice_tts",
                                    slot=f"ckpt_{tts_fp[:16]}",
                                    sha256_hash=tts_ref.sha256_hash,
                                ),
                                artifact_type="voice_tts",
                                artifact_ref=tts_ref,
                                metadata={
                                    "duration_sec": tts_res.duration_sec,
                                    "sample_rate_hz": tts_res.sample_rate_hz,
                                    "source_provider": tts_res.source_provider,
                                    "model_id": tts_res.model_id,
                                    "model_version": tts_res.model_version,
                                    "params_hash": tts_res.params_hash,
                                    "voice_profile_id": tts_res.voice_profile_id,
                                },
                                qa_verified=True,
                            )

                    scene_wav_paths.append(tts_res.audio_path)
                    voice_durations.append(tts_res.duration_sec)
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
                    align_fp = compute_alignment_fingerprint(
                        audio_sha256=tts_res.sha256_hash,
                        transcript_text=scene.narration_text,
                        aligner_name=aligner_name,
                        provider_identity=aligner_identity,
                    )
                    restored_align = (
                        self._checkpoint_store.restore_checkpoint(
                            workspace_id=ws_id,
                            production_run_id=production_run_id,
                            stage="alignment",
                            step_fingerprint=align_fp,
                            expected_artifact_type="word_alignment",
                            destination_path=align_path,
                        )
                        if self._checkpoint_store is not None
                        else None
                    )
                    if restored_align is not None:
                        ameta = restored_align.record.metadata
                        raw_json = json.loads(restored_align.local_path.read_text(encoding="utf-8"))
                        raw_words = raw_json.get("words", []) if isinstance(raw_json, dict) else []
                        words_tuple = tuple(WordTiming.model_validate(w) for w in raw_words)
                        align_res = AlignmentResult(
                            words=words_tuple,
                            transcript_path=restored_align.local_path,
                            sha256_hash=restored_align.record.sha256_hash,
                            source_provider=str(ameta.get("source_provider", aligner_name)),
                            model_id=str(ameta.get("model_id", "checkpoint")),
                            model_version=str(ameta.get("model_version", "1.0")),
                            params_hash=str(ameta.get("params_hash", align_fp)),
                        )
                        align_ref = _artifact_ref_from_checkpoint(
                            restored_align.record, content_type="application/json"
                        )
                        logger.info(
                            "checkpoint_reused",
                            stage="alignment",
                            scene_index=scene.scene_index,
                            sha256=align_res.sha256_hash[:12],
                        )
                    else:
                        align_res = self._aligner.align(
                            audio_path=tts_res.audio_path,
                            transcript_text=scene.narration_text,
                            output_json_path=align_path,
                        )
                        _check_cancel(cancellation_token, f"align_post_scene_{scene.scene_index}")
                        align_ref = self._upload_content_addressed_verified(
                            workspace_id=ws_id,
                            local_path=align_res.transcript_path,
                            artifact_type="word_alignment",
                            extension="json",
                            content_type="application/json",
                            expected_dto_sha256=align_res.sha256_hash,
                        )
                        if self._checkpoint_store is not None:
                            self._checkpoint_store.save_checkpoint(
                                workspace_id=ws_id,
                                production_run_id=production_run_id,
                                stage="alignment",
                                step_fingerprint=align_fp,
                                artifact_id=derive_deterministic_artifact_id(
                                    workspace_id=ws_id,
                                    production_run_id=production_run_id,
                                    role="word_alignment",
                                    slot=f"ckpt_{align_fp[:16]}",
                                    sha256_hash=align_ref.sha256_hash,
                                ),
                                artifact_type="word_alignment",
                                artifact_ref=align_ref,
                                metadata={
                                    "source_provider": align_res.source_provider,
                                    "model_id": align_res.model_id,
                                    "model_version": align_res.model_version,
                                    "params_hash": align_res.params_hash,
                                },
                                qa_verified=True,
                            )

                    scene_word_timings.append(align_res.words)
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

            # 4. Resolve cross-episode reference artifacts & generate scene visuals
            series_slug, episode_number = _parse_series_and_episode(plan.source_reference_id)
            supports_ref_img = _visual_adapter_accepts_reference_image(self._visuals)
            cross_ep_ref_candidates: tuple[VisualReferenceCandidate, ...] = ()
            if supports_ref_img and self._reference_resolver is not None:
                all_ref_ids: list[str] = []
                if plan.visual_continuity is not None:
                    all_ref_ids.extend(plan.visual_continuity.reference_asset_ids)
                for s in plan.scenes:
                    if s.continuity is not None:
                        all_ref_ids.extend(s.continuity.reference_asset_ids)
                    if s.shot_plan is not None:
                        all_ref_ids.extend(s.shot_plan.continuity.reference_asset_ids)
                if all_ref_ids:
                    ref_dir = safe_resolve_path(resolved_work, "references")
                    cross_ep_ref_candidates = self._reference_resolver.resolve_reference_artifacts(
                        workspace_id=ws_id,
                        reference_asset_ids=tuple(dict.fromkeys(all_ref_ids)),
                        destination_dir=ref_dir,
                        series_slug=series_slug or None,
                        max_episode_number=episode_number,
                    )

            scene_asset_paths: list[Path] = []
            scene_media_types: list[VisualMediaType] = []
            scene_visual_results: list[SceneVisualResult] = []
            prompt_specs: list[SceneVisualPromptSpec] = []
            visual_shas: list[str] = []
            shot_qa_results: list[ShotVisualQAResult] = []
            current_ep_candidates: list[VisualReferenceCandidate] = []
            scene_visual_provenance: dict[int, dict[str, Any]] = {}
            vqa_requests = 0
            vqa_in_tokens = 0
            vqa_out_tokens = 0
            vqa_latency_ms = 0
            vqa_cost_usd = _ZERO_USD

            for scene, clip_dur in zip(plan.scenes, clip_durations, strict=True):
                combined_candidates = (*cross_ep_ref_candidates, *current_ep_candidates)
                (
                    vis_res,
                    spec,
                    qa_item,
                    req_cnt,
                    in_tok,
                    out_tok,
                    lat_ms,
                    cost_usd,
                ) = self._generate_and_review_scene_visual(
                    plan=plan,
                    scene=scene,
                    clip_dur=clip_dur,
                    resolved_work=resolved_work,
                    ws_id=ws_id,
                    production_run_id=production_run_id,
                    prior_scene_paths=scene_asset_paths,
                    supports_ref_img=supports_ref_img,
                    cancellation_token=cancellation_token,
                    reference_candidates=combined_candidates,
                    series_slug=series_slug,
                    episode_number=episode_number,
                )
                prompt_specs.append(spec)
                scene_visual_results.append(vis_res)
                scene_asset_paths.append(vis_res.asset_path)
                scene_media_types.append(vis_res.media_type)
                new_cand = build_scene_reference_candidate(
                    scene=scene,
                    visual=vis_res,
                    visual_continuity=plan.visual_continuity,
                    series_slug=series_slug,
                    episode_number=episode_number,
                )
                if new_cand is not None:
                    current_ep_candidates.append(new_cand)
                if qa_item is not None:
                    shot_qa_results.append(qa_item)
                    vqa_requests += req_cnt
                    vqa_in_tokens += in_tok
                    vqa_out_tokens += out_tok
                    vqa_latency_ms += lat_ms
                    vqa_cost_usd += cost_usd

            visual_qa_report: BatchVisualQAReport | None = None
            visual_qa_report_ref: ArtifactRef | None = None
            if shot_qa_results:
                visual_qa_report = build_batch_visual_qa_report(
                    shot_qa_results,
                    total_reviewer_requests=vqa_requests,
                    total_input_tokens=vqa_in_tokens,
                    total_output_tokens=vqa_out_tokens,
                    total_latency_ms=vqa_latency_ms,
                    total_cost_usd=vqa_cost_usd,
                )
                vqa_path = safe_resolve_path(resolved_work, "output/visual_qa_report.json")
                vqa_path.parent.mkdir(parents=True, exist_ok=True)
                vqa_path.write_text(
                    json.dumps(
                        visual_qa_report.model_dump(mode="json"),
                        sort_keys=True,
                        indent=2,
                        ensure_ascii=True,
                    ),
                    encoding="utf-8",
                )
                visual_qa_report_ref = self._upload_content_addressed_verified(
                    workspace_id=ws_id,
                    local_path=vqa_path,
                    artifact_type="visual_qa_report",
                    extension="json",
                    content_type="application/json",
                )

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
                visual_qa_report=visual_qa_report,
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

            scenes_by_idx = {s.scene_index: s for s in plan.scenes}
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
                scene_obj = scenes_by_idx[vis_res.scene_index]
                scene_visual_provenance[vis_res.scene_index] = (
                    build_scene_visual_provenance_metadata(
                        scene=scene_obj,
                        visual=vis_res,
                        visual_continuity=plan.visual_continuity,
                        series_slug=series_slug,
                        episode_number=episode_number,
                        object_key=vis_ref.object_key,
                    )
                )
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

            # 5. Generate BGM & execute two-pass -14 LUFS sidechain audio mix (checkpointed)
            _check_cancel(cancellation_token, "bgm")
            bgm_path = safe_resolve_path(resolved_work, "audio/bgm_raw.wav")
            bgm_dur_req = total_audio_dur + 1.0
            bgm_provider_name = type(self._bgm).__name__
            bgm_identity = extract_bgm_provider_identity(self._bgm)
            bgm_fp = compute_bgm_fingerprint(
                mood=plan.bgm_mood,
                duration_sec=bgm_dur_req,
                provider_name=bgm_provider_name,
                provider_identity=bgm_identity,
            )
            restored_bgm = (
                self._checkpoint_store.restore_checkpoint(
                    workspace_id=ws_id,
                    production_run_id=production_run_id,
                    stage="bgm",
                    step_fingerprint=bgm_fp,
                    expected_artifact_type="bgm",
                    destination_path=bgm_path,
                )
                if self._checkpoint_store is not None
                else None
            )
            if restored_bgm is not None:
                bmeta = restored_bgm.record.metadata
                bgm_res = BGMAudioResult(
                    audio_path=restored_bgm.local_path,
                    duration_sec=float(bmeta.get("duration_sec", bgm_dur_req)),
                    sample_rate_hz=int(bmeta.get("sample_rate_hz", 48_000)),
                    sha256_hash=restored_bgm.record.sha256_hash,
                    source_provider=str(bmeta.get("source_provider", bgm_provider_name)),
                    model_id=str(bmeta.get("model_id", "checkpoint")),
                    model_version=str(bmeta.get("model_version", "1.0")),
                    params_hash=str(bmeta.get("params_hash", bgm_fp)),
                )
                bgm_ref = _artifact_ref_from_checkpoint(
                    restored_bgm.record, content_type="audio/wav"
                )
                logger.info("checkpoint_reused", stage="bgm", sha256=bgm_res.sha256_hash[:12])
            else:
                bgm_res = self._bgm.generate_bgm(
                    mood=plan.bgm_mood,
                    duration_sec=bgm_dur_req,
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
                if self._checkpoint_store is not None:
                    self._checkpoint_store.save_checkpoint(
                        workspace_id=ws_id,
                        production_run_id=production_run_id,
                        stage="bgm",
                        step_fingerprint=bgm_fp,
                        artifact_id=derive_deterministic_artifact_id(
                            workspace_id=ws_id,
                            production_run_id=production_run_id,
                            role="bgm",
                            slot=f"ckpt_{bgm_fp[:16]}",
                            sha256_hash=bgm_ref.sha256_hash,
                        ),
                        artifact_type="bgm",
                        artifact_ref=bgm_ref,
                        metadata={
                            "duration_sec": bgm_res.duration_sec,
                            "sample_rate_hz": bgm_res.sample_rate_hz,
                            "source_provider": bgm_res.source_provider,
                            "model_id": bgm_res.model_id,
                            "model_version": bgm_res.model_version,
                            "params_hash": bgm_res.params_hash,
                        },
                        qa_verified=True,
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
            bgm_vol = float(getattr(self._audio_mixer, "_bgm_volume", 0.10))
            mix_fp = compute_audio_mix_fingerprint(
                voice_master_sha256=voice_master_ref.sha256_hash,
                bgm_sha256=bgm_ref.sha256_hash,
                duration_sec=total_audio_dur,
                target_lufs=plan.target_lufs,
                bgm_volume=bgm_vol,
            )
            restored_mix = (
                self._checkpoint_store.restore_checkpoint(
                    workspace_id=ws_id,
                    production_run_id=production_run_id,
                    stage="audio_mix",
                    step_fingerprint=mix_fp,
                    expected_artifact_type="mixed_audio",
                    destination_path=mixed_audio_path,
                )
                if self._checkpoint_store is not None
                else None
            )
            if restored_mix is not None:
                mmeta = restored_mix.record.metadata
                audio_mix_res = AudioMixResult(
                    mixed_audio_path=restored_mix.local_path,
                    duration_sec=float(mmeta.get("duration_sec", total_audio_dur)),
                    sha256_hash=restored_mix.record.sha256_hash,
                    target_lufs=float(mmeta.get("target_lufs", plan.target_lufs)),
                    bgm_volume=float(mmeta.get("bgm_volume", bgm_vol)),
                    sample_rate_hz=int(mmeta.get("sample_rate_hz", 48_000)),
                    pass1_stats=LoudnessStats.model_validate(mmeta["pass1_stats"]),
                    filtergraph_sha256=str(mmeta["filtergraph_sha256"]),
                )
                mixed_audio_ref = _artifact_ref_from_checkpoint(
                    restored_mix.record, content_type="audio/wav"
                )
                logger.info(
                    "checkpoint_reused",
                    stage="audio_mix",
                    sha256=audio_mix_res.sha256_hash[:12],
                )
            else:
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
                if self._checkpoint_store is not None:
                    self._checkpoint_store.save_checkpoint(
                        workspace_id=ws_id,
                        production_run_id=production_run_id,
                        stage="audio_mix",
                        step_fingerprint=mix_fp,
                        artifact_id=derive_deterministic_artifact_id(
                            workspace_id=ws_id,
                            production_run_id=production_run_id,
                            role="mixed_audio",
                            slot=f"ckpt_{mix_fp[:16]}",
                            sha256_hash=mixed_audio_ref.sha256_hash,
                        ),
                        artifact_type="mixed_audio",
                        artifact_ref=mixed_audio_ref,
                        metadata={
                            "duration_sec": audio_mix_res.duration_sec,
                            "target_lufs": audio_mix_res.target_lufs,
                            "bgm_volume": audio_mix_res.bgm_volume,
                            "sample_rate_hz": audio_mix_res.sample_rate_hz,
                            "pass1_stats": audio_mix_res.pass1_stats.model_dump(mode="json"),
                            "filtergraph_sha256": audio_mix_res.filtergraph_sha256,
                        },
                        qa_verified=True,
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

            # 6. Render final 9:16 MP4 (checkpointed ONLY after TechnicalQAGate passes)
            _check_cancel(cancellation_token, "render")
            final_mp4_path = safe_resolve_path(resolved_work, "output/final_short.mp4")
            ffmpeg_ver_for_fp = (
                detect_ffmpeg_version(
                    ffmpeg_bin=str(getattr(self._renderer, "_ffmpeg_bin", "ffmpeg"))
                )
                if self._checkpoint_store is not None
                else "uncached"
            )
            renderer_identity = extract_renderer_identity(self._renderer)
            render_fp = compute_final_render_fingerprint(
                scene_asset_sha256s=visual_shas,
                scene_media_types=scene_media_types,
                clip_durations=clip_durations,
                transition_durations=eff_transitions,
                xfade_offsets=xfade_offsets,
                mixed_audio_sha256=mixed_audio_ref.sha256_hash,
                subtitles_ass_sha256=ass_ref.sha256_hash,
                width=plan.width,
                height=plan.height,
                fps=plan.fps,
                prefer_qsv=prefer_qsv,
                ffmpeg_version=ffmpeg_ver_for_fp,
                renderer_identity=renderer_identity,
            )
            restored_render = (
                self._checkpoint_store.restore_checkpoint(
                    workspace_id=ws_id,
                    production_run_id=production_run_id,
                    stage="final_render",
                    step_fingerprint=render_fp,
                    expected_artifact_type="final_video",
                    destination_path=final_mp4_path,
                    require_qa_verified=True,
                )
                if self._checkpoint_store is not None
                else None
            )
            if restored_render is not None:
                rmeta = restored_render.record.metadata
                render_res = RenderResult(
                    video_path=restored_render.local_path,
                    sha256_hash=restored_render.record.sha256_hash,
                    byte_size=restored_render.record.byte_size,
                    ffmpeg_version=str(rmeta.get("ffmpeg_version", ffmpeg_ver_for_fp)),
                    video_encoder=rmeta["video_encoder"],
                    width=int(rmeta.get("width", plan.width)),
                    height=int(rmeta.get("height", plan.height)),
                    fps=int(rmeta.get("fps", plan.fps)),
                    duration_sec=float(rmeta["duration_sec"]),
                    filtergraph_sha256=str(rmeta["filtergraph_sha256"]),
                )
                logger.info(
                    "checkpoint_reused",
                    stage="final_render",
                    sha256=render_res.sha256_hash[:12],
                )
            else:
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
            qa_report_payload: dict[str, Any] = qa_report.model_dump(mode="json")
            if visual_qa_report is not None:
                qa_report_payload["visual_qa"] = visual_qa_report.model_dump(mode="json")
            qa_report_path = safe_resolve_path(resolved_work, "output/qa_report.json")
            qa_report_path.write_text(
                json.dumps(
                    qa_report_payload,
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

            # 8. Upload final MP4, save verified final_render checkpoint, and emit AssetManifestV2
            _check_cancel(cancellation_token, "upload_final_video")
            final_video_ref = self._upload_content_addressed_verified(
                workspace_id=ws_id,
                local_path=render_res.video_path,
                artifact_type="final_video",
                extension="mp4",
                content_type="video/mp4",
                expected_dto_sha256=render_res.sha256_hash,
            )
            if self._checkpoint_store is not None and restored_render is None and qa_report.passed:
                self._checkpoint_store.save_checkpoint(
                    workspace_id=ws_id,
                    production_run_id=production_run_id,
                    stage="final_render",
                    step_fingerprint=render_fp,
                    artifact_id=derive_deterministic_artifact_id(
                        workspace_id=ws_id,
                        production_run_id=production_run_id,
                        role="final_video",
                        slot=f"ckpt_{render_fp[:16]}",
                        sha256_hash=final_video_ref.sha256_hash,
                    ),
                    artifact_type="final_video",
                    artifact_ref=final_video_ref,
                    metadata={
                        "ffmpeg_version": render_res.ffmpeg_version,
                        "video_encoder": render_res.video_encoder,
                        "width": render_res.width,
                        "height": render_res.height,
                        "fps": render_res.fps,
                        "duration_sec": render_res.duration_sec,
                        "filtergraph_sha256": render_res.filtergraph_sha256,
                    },
                    qa_verified=True,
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
                visual_qa_status=(
                    visual_qa_report.overall_status if visual_qa_report is not None else "N/A"
                ),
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
                visual_qa_report=visual_qa_report,
                visual_qa_report_ref=visual_qa_report_ref,
                contact_sheet_path=contact_sheet_path,
                contact_sheet_ref=contact_sheet_ref,
                contact_sheet_manifest_path=contact_sheet_manifest_path,
                scene_visual_results=tuple(scene_visual_results),
                scene_visual_provenance=scene_visual_provenance,
            )
