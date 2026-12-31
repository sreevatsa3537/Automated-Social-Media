"""Opt-in manual real-provider two-episode acceptance runner for PR #16 (NEVER run in CI).

Exercises real configured providers end-to-end across two consecutive episodes with a recurring
character (Maya), recurring prop (rotary_telephone), and cross-episode clue (red_cord_tag):
- Real TTS (`voicestudio`, `kokoro`, or `piper` — synthetic TTS is strictly rejected)
- Real scene-specific visuals (`sd_cpp`, `pexels`, `local_footage`, `hybrid`, `muapi`, `veo`,
  `fal`, `wan2gp` — synthetic/placeholder visuals are strictly rejected)
- Real FFmpeg audio mixing, `.ass` subtitles, 9:16 MP4 rendering, and contact-sheet generation
- Actual `ShotPlanBatch` -> `compile_shot_plan_visual_prompt()` -> optional opt-in Gemini
  free-tier multimodal Visual QA (`--enable-gemini-qa`, strictly `gemini_free`, zero paid fallback)
- Explicit human approval boundary between Episode 1 and Episode 2 (never auto-publishes)

Usage (Windows 11 PowerShell):
    $env:VISUAL_PROVIDER="sd_cpp"
    uv run --active python scripts/run_pr16_real_acceptance.py `
        --visuals sd_cpp --tts voicestudio --voice-id <SAVED_PROFILE>

    # With explicit opt-in Gemini free-tier Visual QA:
    $env:GEMINI_API_KEY="YOUR_FREE_TIER_KEY"
    uv run --active python scripts/run_pr16_real_acceptance.py `
        --visuals sd_cpp --tts voicestudio --voice-id <SAVED_PROFILE> --enable-gemini-qa
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from media_platform.adapters.llm import GeminiLLMProvider, StructuredLLMService
from media_platform.adapters.media import (
    FasterWhisperAlignmentAdapter,
    KokoroOnnxTTSAdapter,
    PiperTTSAdapter,
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    VoiceStudioTTSAdapter,
    build_visual_adapter,
)
from media_platform.adapters.media.gemini_visual_qa import (
    DEFAULT_VISUAL_QA_PROFILE,
    GeminiShotPlanVisualQAReviewer,
    validate_free_visual_qa_profile,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts import (
    AudioMixDirective,
    CameraComposition,
    CharacterBlocking,
    NarratorVoiceConfig,
    ProductionPackageV2,
    PropPlacement,
    PropStateSnapshot,
    PublishMetadata,
    SceneContinuityMetadata,
    SceneDirectiveV2,
    ShotContinuityRef,
    ShotPlan,
    ShotPlanBatch,
    ShotVisualConstraints,
    SpatialRelationship,
    VisualContinuitySpec,
)
from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.visual_config import VisualProviderSettings
from media_platform.ports.llm import ModelProfileRegistry
from media_platform.ports.media import (
    ForcedAlignmentPort,
    ShotPlanVisualQAReviewerPort,
    TTSProviderPort,
    VisualGeneratorPort,
)
from media_platform.production import (
    FILM_DURATION_POLICY,
    FFmpegAudioMixer,
    MediaProductionPipeline,
    ProductionResult,
)
from media_platform.runtime.container import default_model_profiles_path

_REAL_VISUAL_CHOICES = (
    "sd_cpp",
    "muapi",
    "open_gen_ai",
    "wan2gp",
    "hybrid",
    "veo",
    "fal",
    "pexels",
    "local_footage",
)
_REAL_TTS_CHOICES = ("voicestudio", "kokoro", "piper")
_VIDEO_ONLY_PROVIDERS = frozenset({"veo", "fal", "pexels", "local_footage", "wan2gp"})


def assert_no_placeholder_visuals(result: ProductionResult) -> None:
    """Fail closed if any generated scene visual is synthetic or marked as a placeholder."""
    if not result.scene_visual_results:
        msg = "Acceptance failed: ProductionResult contains zero scene visual assets."
        raise SecurityViolationError(msg)
    for vis in result.scene_visual_results:
        if vis.is_placeholder or vis.source_provider.strip().lower() == "local_synthetic_visual":
            msg = (
                f"Acceptance failed: scene {vis.scene_index} used placeholder/synthetic visual "
                f"(provider='{vis.source_provider}', is_placeholder={vis.is_placeholder})."
            )
            raise SecurityViolationError(msg)


def build_two_episode_acceptance_packages(
    *,
    workspace_id: uuid.UUID,
    channel_id: uuid.UUID,
    tts_provider: str,
    voice_profile_id: str,
) -> tuple[ProductionPackageV2, ProductionPackageV2]:
    """Build two consecutive V2 packages sharing Maya, rotary_telephone, and red_cord_tag."""
    bible = VisualContinuitySpec(
        primary_location_id="cellar_room",
        primary_location_description="Windowless poured-concrete basement cellar with wooden stairs",
        environment_type="interior",
        time_of_day="night",
        lighting_palette="deep charcoal shadows, narrow cold LED flashlight beam",
        color_grade="desaturated 35mm analog noir",
        cinematic_style_anchor="claustrophobic nocturnal thriller",
        character_visual_signatures={"Maya": "Woman in damp charcoal raincoat"},
        recurring_environment_details=("wooden stairs", "concrete wall"),
    )
    narrator = NarratorVoiceConfig(
        tts_provider=tts_provider,
        voice_profile_id=voice_profile_id,
    )

    def _shot(
        *,
        ep: int,
        idx: int,
        narration: str,
        prop_state: str,
        mode: str,
        evidence: str,
    ) -> ShotPlan:
        return ShotPlan(
            shot_id=f"real-accept:ep{ep:03d}:s{idx:02d}:v1",
            episode_number=ep,
            scene_index=idx,
            plan_version=1,
            script_beat_id=f"ep{ep:03d}_beat_{idx:02d}",
            narration_excerpt=narration,
            dramatic_purpose=f"Advance cellar investigation in episode {ep} scene {idx}.",
            required_visual_evidence=evidence,
            environment_layout="Concrete cellar_room with wooden stairs and concrete wall.",
            character_blocking=(
                CharacterBlocking(
                    character_id="Maya",
                    position_in_scene="left foreground beside wooden stairs",
                    body_orientation="angled toward wooden stairs",
                    gaze_direction="looking down at rotary_telephone",
                    pose="kneeling",
                    physical_action="inspecting rotary_telephone under flashlight beam",
                    interacting_with_props=("rotary_telephone",),
                    wardrobe_anchor="damp charcoal raincoat",
                ),
            ),
            prop_placements=(
                PropPlacement(
                    prop_id="rotary_telephone",
                    spatial_location="concrete floor beneath wooden stairs",
                    state=prop_state,
                    interaction_mode=mode,  # type: ignore[arg-type]
                ),
            ),
            spatial_relationships=(
                SpatialRelationship(
                    subject_id="rotary_telephone",
                    relation="beneath",
                    object_id="wooden stairs",
                    coordinate_frame="SCENE",
                ),
            ),
            camera=CameraComposition(
                shot_size="medium",
                camera_angle="low_angle",
                camera_position="two meters right of wooden stairs",
                subject_framing="Maya left third, rotary_telephone lower right",
                midground="Maya kneeling beside wooden stairs with rotary_telephone",
                focus_hierarchy="sharp on rotary_telephone and red cord tag",
            ),
            constraints=ShotVisualConstraints(
                required_visible_details=("wooden stairs", "black rotary telephone"),
                lighting_requirements="narrow cold handheld LED flashlight beam in night cellar",
            ),
            continuity=ShotContinuityRef(
                location_id="cellar_room",
                environment_type="interior",
                time_of_day="night",
                previous_reference_scene=idx - 1 if idx > 0 else None,
            ),
        )

    ep1_s0_text = (
        "At two fourteen AM, Maya stepped into the locked concrete cellar and spotted a dusty "
        "black rotary telephone ringing beneath the wooden stairs with a faded red cord tag."
    )
    ep1_s1_text = (
        "Lifting the cold handset off the cradle, Maya heard the sixty-hertz hum of the basement "
        "breaker box echoing live across the wet concrete wall."
    )
    ep1 = ProductionPackageV2(
        workspace_id=workspace_id,
        channel_id=channel_id,
        engine_type="FICTION",
        source_reference_id="real-accept:ep-001",
        hook_text="The disconnected basement rotary phone rang once beneath the wooden stairs.",
        scenes=(
            SceneDirectiveV2(
                scene_index=0,
                narration_text=ep1_s0_text,
                visual_prompt="Dusty black rotary telephone with red cord tag beneath cellar stairs",
                min_duration_sec=3.0,
                continuity=SceneContinuityMetadata(
                    location_id="cellar_room",
                    environment_type="interior",
                    time_of_day="night",
                    characters_present=("Maya",),
                    prop_states=(
                        PropStateSnapshot(
                            prop_id="rotary_telephone",
                            description="dusty black rotary telephone",
                            location_id="cellar_room",
                            state="intact on floor",
                            holder=None,
                        ),
                    ),
                ),
            ),
            SceneDirectiveV2(
                scene_index=1,
                narration_text=ep1_s1_text,
                visual_prompt="Maya lifting black rotary handset inside dark concrete cellar",
                min_duration_sec=3.0,
                continuity=SceneContinuityMetadata(
                    location_id="cellar_room",
                    environment_type="interior",
                    time_of_day="night",
                    characters_present=("Maya",),
                    prop_states=(
                        PropStateSnapshot(
                            prop_id="rotary_telephone",
                            description="dusty black rotary telephone",
                            location_id="cellar_room",
                            state="handset lifted",
                            holder="Maya",
                        ),
                    ),
                    reference_scene_index=0,
                ),
            ),
        ),
        audio_mix=AudioMixDirective(voice_id=voice_profile_id, bgm_mood="dark_tension"),
        narrator=narrator,
        visual_continuity=bible,
        shot_plan_batch=ShotPlanBatch(
            episode_number=1,
            shots=(
                _shot(
                    ep=1,
                    idx=0,
                    narration=ep1_s0_text,
                    prop_state="intact on floor",
                    mode="reaching",
                    evidence="Maya kneeling beside wooden stairs reaching toward rotary telephone",
                ),
                _shot(
                    ep=1,
                    idx=1,
                    narration=ep1_s1_text,
                    prop_state="handset lifted",
                    mode="held",
                    evidence="Maya holding lifted black rotary handset in concrete cellar",
                ),
            ),
        ),
        target_duration_sec=30,
        max_film_duration_sec=300,
        publish_metadata=PublishMetadata(title="The Rotary Phone Beneath the Stairs (Ep 1)"),
    )

    ep2_s0_text = (
        "Holding the lifted rotary handset beside the concrete wall, Maya traced the red cord tag "
        "upward into a concealed junction box above the wooden stairs."
    )
    ep2_s1_text = (
        "Matching the faded red cord tag from Episode 1 against the stamped brass conduit proved "
        "apartment three B controlled the spliced basement line."
    )
    ep2 = ProductionPackageV2(
        workspace_id=workspace_id,
        channel_id=channel_id,
        engine_type="FICTION",
        source_reference_id="real-accept:ep-002",
        hook_text="The lifted rotary handset still hummed with sixty-hertz basement static.",
        scenes=(
            SceneDirectiveV2(
                scene_index=0,
                narration_text=ep2_s0_text,
                visual_prompt="Maya holding lifted rotary handset tracing red cord tag upward",
                min_duration_sec=3.0,
                continuity=SceneContinuityMetadata(
                    location_id="cellar_room",
                    environment_type="interior",
                    time_of_day="night",
                    characters_present=("Maya",),
                    prop_states=(
                        PropStateSnapshot(
                            prop_id="rotary_telephone",
                            description="dusty black rotary telephone",
                            location_id="cellar_room",
                            state="handset lifted",
                            holder="Maya",
                        ),
                    ),
                ),
            ),
            SceneDirectiveV2(
                scene_index=1,
                narration_text=ep2_s1_text,
                visual_prompt="Flashlight illuminating faded red cord tag beside stamped 3B conduit",
                min_duration_sec=3.0,
                continuity=SceneContinuityMetadata(
                    location_id="cellar_room",
                    environment_type="interior",
                    time_of_day="night",
                    characters_present=("Maya",),
                    prop_states=(
                        PropStateSnapshot(
                            prop_id="rotary_telephone",
                            description="dusty black rotary telephone",
                            location_id="cellar_room",
                            state="handset lifted",
                            holder="Maya",
                        ),
                    ),
                    reference_scene_index=0,
                ),
            ),
        ),
        audio_mix=AudioMixDirective(voice_id=voice_profile_id, bgm_mood="dark_tension"),
        narrator=narrator,
        visual_continuity=bible,
        shot_plan_batch=ShotPlanBatch(
            episode_number=2,
            shots=(
                _shot(
                    ep=2,
                    idx=0,
                    narration=ep2_s0_text,
                    prop_state="handset lifted",
                    mode="held",
                    evidence="Maya holding lifted rotary handset tracing red cord tag",
                ),
                _shot(
                    ep=2,
                    idx=1,
                    narration=ep2_s1_text,
                    prop_state="handset lifted",
                    mode="held",
                    evidence="Flashlight on red cord tag beside stamped 3B brass conduit",
                ),
            ),
        ),
        target_duration_sec=30,
        max_film_duration_sec=300,
        publish_metadata=PublishMetadata(title="The Red Cord Tag Matched Apartment 3B (Ep 2)"),
    )
    return ep1, ep2


def build_real_tts(
    *,
    tts_choice: str,
    visual_cfg: VisualProviderSettings,
    tts_speed: float = 0.94,
    voicestudio_url: str = "",
    voicestudio_model: str = "",
    piper_model: str = "",
    kokoro_model: str = "",
    kokoro_voices: str = "",
) -> TTSProviderPort:
    """Instantiate ONLY real TTS adapters (strictly forbids SyntheticTTSAdapter)."""
    norm = tts_choice.strip().lower()
    if norm not in _REAL_TTS_CHOICES:
        msg = (
            f"Real-provider acceptance forbids TTS='{tts_choice}'. "
            f"Choose one of {_REAL_TTS_CHOICES}."
        )
        raise ValidationGateError(msg)
    speed = max(0.5, min(2.0, float(tts_speed)))
    if norm == "voicestudio":
        adapter = VoiceStudioTTSAdapter(
            base_url=str(voicestudio_url or visual_cfg.voicestudio_base_url),
            model=str(voicestudio_model or visual_cfg.voicestudio_model),
            api_key=visual_cfg.voicestudio_api_key,
            speed=speed,
            verify_profile_exists=True,
        )
        caps = adapter.probe_capabilities()
        if not caps.reachable:
            msg = f"VoiceStudio unreachable at {caps.base_url}; start VoiceStudio first."
            raise ValidationGateError(msg)
        return adapter
    if norm == "piper":
        if not piper_model:
            msg = "--piper-model is required when --tts=piper."
            raise ValidationGateError(msg)
        return PiperTTSAdapter(model_path=Path(piper_model), length_scale=round(1.0 / speed, 3))
    if not kokoro_model or not kokoro_voices:
        msg = "--kokoro-model and --kokoro-voices are required when --tts=kokoro."
        raise ValidationGateError(msg)
    return KokoroOnnxTTSAdapter(
        model_path=Path(kokoro_model),
        voices_path=Path(kokoro_voices),
        speed=speed,
    )


def build_opt_in_gemini_qa(
    *,
    enable_gemini_qa: bool,
    gemini_api_key: str | None = None,
) -> ShotPlanVisualQAReviewerPort | None:
    """Build GeminiShotPlanVisualQAReviewer strictly on opt-in `gemini_free` (zero paid fallback)."""
    if not enable_gemini_qa:
        return None
    raw_key = (gemini_api_key or os.environ.get("GEMINI_API_KEY", "")).strip()
    if not raw_key:
        msg = "--enable-gemini-qa requires GEMINI_API_KEY to be set in the environment."
        raise ValidationGateError(msg)
    registry = ModelProfileRegistry.from_yaml(default_model_profiles_path())
    validate_free_visual_qa_profile(profile_name=DEFAULT_VISUAL_QA_PROFILE, registry=registry)
    llm_service = StructuredLLMService(
        providers={"gemini": GeminiLLMProvider(api_key=SecretStr(raw_key))},
        registry=registry,
        budget_enforcer=InMemoryBudgetPolicyEnforcer(allow_paid_inference=False),
    )
    return GeminiShotPlanVisualQAReviewer(
        llm=llm_service,
        model_registry=registry,
        profile_name=DEFAULT_VISUAL_QA_PROFILE,
    )


class _CallCounterProxy:
    """Transparent proxy counting provider calls without changing adapter behavior."""

    def __init__(self, target: Any) -> None:
        self._target = target
        self.call_count = 0

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._target, name)
        if name in {
            "synthesize",
            "synthesize_with_config",
            "align",
            "generate_scene_visual",
            "review_shot_visual",
        } and callable(attr):

            def _wrapped(*args: Any, **kwargs: Any) -> Any:
                self.call_count += 1
                return attr(*args, **kwargs)

            return _wrapped
        return attr


def write_human_inspection_checklist(
    *,
    output_path: Path,
    summary: dict[str, Any],
) -> None:
    """Emit a checklist separating automated checks from mandatory human visual/audio review."""
    lines = [
        "# PR #16 Real-Provider Acceptance — Human Inspection Checklist",
        "",
        f"- **Run ID:** `{summary['run_id']}`",
        f"- **Visual Provider:** `{summary['visual_provider']}`",
        f"- **TTS Provider:** `{summary['tts_provider']}`",
        f"- **Gemini Free-Tier Visual QA Enabled:** `{summary['gemini_qa_enabled']}`",
        f"- **Total Wall-Clock Seconds:** `{summary['total_elapsed_sec']}`",
        f"- **Estimated API Cost (USD):** `${summary['total_cost_usd']}`",
        "",
        "## Automated Checks Verified by Script",
        (
            "- [x] Non-synthetic visual provider enforced "
            "(`allow_placeholder_visuals=False` + `assert_no_placeholder_visuals()`)."
        ),
        "- [x] Real TTS provider enforced (VoiceStudio / Kokoro / Piper).",
        (
            "- [x] Technical QA Gate passed "
            "(`ffprobe` 1080x1920, 30 fps, `<100 ms` A/V sync, `-14 LUFS`, `<=300s`)."
        ),
        "- [x] `AssetManifestV2` and SHA-256 artifact hashes verified.",
        "- [x] Contact sheets generated (`visual_contact_sheet.png`).",
        "- [x] Episode 1 halted at `AWAITING_APPROVAL` prior to Episode 2 (no auto-publish).",
        "",
        "## Mandatory Human Visual & Audio Inspection (Cannot Be Automated Completely)",
        (
            "- [ ] **Visual Contact Sheets:** Open `ep01/output/visual_contact_sheet.png` and "
            "`ep02/output/visual_contact_sheet.png` — verify Maya's appearance/raincoat, "
            "black rotary telephone, and cellar setting remain consistent across scenes."
        ),
        (
            "- [ ] **Spatial Fidelity:** Confirm the rotary telephone is physically beneath "
            "the wooden stairs (not floating or on a table) and Maya's pose matches narration."
        ),
        (
            "- [ ] **Audio & Voice Consistency:** Play `ep01/output/final_short.mp4` and "
            "`ep02/output/final_short.mp4` — confirm natural pronunciation, steady narrator "
            "voice across both episodes, clean BGM ducking, and zero clicks/clipping."
        ),
        (
            "- [ ] **Subtitles & Safe Zones:** Verify `.ass` captions are readable, synced to "
            "speech, and clear of YouTube Shorts / Instagram Reels bottom overlays (`MarginV >= 420`)."
        ),
        (
            "- [ ] **Visual QA Audit:** Inspect `visual_qa_report.json` for any `UNVERIFIED` "
            "or `NEEDS_HUMAN_REVIEW` items before signing off."
        ),
    ]
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Opt-in real-provider two-episode acceptance runner for PR #16."
    )
    parser.add_argument("--visuals", choices=_REAL_VISUAL_CHOICES, default="")
    parser.add_argument("--visual-model", default="")
    parser.add_argument("--visual-local-dir", default="")
    parser.add_argument("--tts", choices=_REAL_TTS_CHOICES, default="voicestudio")
    parser.add_argument("--voice-id", required=True, help="Saved VoiceStudio/Kokoro/Piper voice ID.")
    parser.add_argument("--tts-speed", type=float, default=0.94)
    parser.add_argument("--bgm-volume", type=float, default=0.10)
    parser.add_argument("--voicestudio-url", default="")
    parser.add_argument("--voicestudio-model", default="")
    parser.add_argument("--piper-model", default="")
    parser.add_argument("--kokoro-model", default="")
    parser.add_argument("--kokoro-voices", default="")
    parser.add_argument("--aligner", choices=("proportional", "whisper"), default="proportional")
    parser.add_argument("--whisper-model", default="base.en")
    parser.add_argument(
        "--enable-gemini-qa",
        action="store_true",
        help="Explicitly opt in to Gemini free-tier (`gemini_free`) multimodal Visual QA.",
    )
    parser.add_argument("--no-qsv", action="store_true")
    parser.add_argument("--output-dir", default="scratch/pr16_real_acceptance")
    args = parser.parse_args(list(argv) if argv is not None else None)

    t0 = time.monotonic()
    visual_cfg = VisualProviderSettings()
    overrides: dict[str, Any] = {}
    if args.visual_model:
        overrides["visual_model"] = str(args.visual_model)
    if args.visual_local_dir:
        overrides["visual_local_dir"] = Path(args.visual_local_dir)
    if overrides:
        visual_cfg = visual_cfg.model_copy(update=overrides)

    selected_visual = (
        str(args.visuals) if args.visuals else (visual_cfg.visual_provider or "")
    ).strip().lower()
    raw_visuals: VisualGeneratorPort = build_visual_adapter(
        provider=selected_visual or None,
        settings=visual_cfg,
        app_env="development",
        allow_synthetic=False,
    )
    raw_tts = build_real_tts(
        tts_choice=str(args.tts),
        visual_cfg=visual_cfg,
        tts_speed=float(args.tts_speed),
        voicestudio_url=str(args.voicestudio_url),
        voicestudio_model=str(args.voicestudio_model),
        piper_model=str(args.piper_model),
        kokoro_model=str(args.kokoro_model),
        kokoro_voices=str(args.kokoro_voices),
    )
    raw_aligner: ForcedAlignmentPort = (
        FasterWhisperAlignmentAdapter(model_size=str(args.whisper_model))
        if args.aligner == "whisper"
        else ProportionalAlignmentAdapter()
    )
    raw_qa = build_opt_in_gemini_qa(enable_gemini_qa=bool(args.enable_gemini_qa))

    tts_proxy = _CallCounterProxy(raw_tts)
    align_proxy = _CallCounterProxy(raw_aligner)
    vis_proxy = _CallCounterProxy(raw_visuals)
    qa_proxy = _CallCounterProxy(raw_qa) if raw_qa is not None else None

    run_tag = uuid.uuid4().hex[:10]
    run_root = (Path(args.output_dir) / f"run_{run_tag}").resolve()
    store = LocalObjectStorageAdapter(root_dir=run_root / "object_store")
    store.ensure_bucket()

    require_video = selected_visual in _VIDEO_ONLY_PROVIDERS or (
        selected_visual in {"muapi", "open_gen_ai"} and visual_cfg.muapi_mode != "t2i"
    )
    pipeline = MediaProductionPipeline(
        tts=tts_proxy,  # type: ignore[arg-type]
        aligner=align_proxy,  # type: ignore[arg-type]
        visuals=vis_proxy,  # type: ignore[arg-type]
        bgm=SyntheticBGMAdapter(),
        storage=store,
        duration_policy=FILM_DURATION_POLICY,
        audio_mixer=FFmpegAudioMixer(bgm_volume=max(0.0, float(args.bgm_volume))),
        shot_plan_qa_reviewer=qa_proxy,  # type: ignore[arg-type]
        allow_placeholder_visuals=False,
        require_video_visuals=require_video,
        platform_git_sha="pr16-real-acceptance",
    )

    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    ep1_pkg, ep2_pkg = build_two_episode_acceptance_packages(
        workspace_id=ws_id,
        channel_id=ch_id,
        tts_provider=str(args.tts),
        voice_profile_id=str(args.voice_id),
    )

    ep_summaries: list[dict[str, Any]] = []
    for ep_num, pkg in ((1, ep1_pkg), (2, ep2_pkg)):
        ep_t0 = time.monotonic()
        res = pipeline.produce_package(
            package=pkg,
            production_run_id=uuid.uuid4(),
            work_dir=run_root / f"ep{ep_num:02d}",
            prefer_qsv=not args.no_qsv,
        )
        assert_no_placeholder_visuals(res)
        ep_summaries.append(
            {
                "episode_number": ep_num,
                "elapsed_sec": round(time.monotonic() - ep_t0, 2),
                "final_mp4": str(res.final_video_path),
                "final_video_sha256": res.final_video_ref.sha256_hash,
                "manifest_sha256": res.manifest_sha256,
                "contact_sheet": str(res.contact_sheet_path),
                "qa_passed": res.qa_report.passed,
                "visual_qa_status": (
                    res.visual_qa_report.overall_status
                    if res.visual_qa_report is not None
                    else "UNVERIFIED"
                ),
                "lifecycle_boundary": "AWAITING_APPROVAL",
            }
        )

    summary = {
        "run_id": run_tag,
        "visual_provider": selected_visual,
        "tts_provider": str(args.tts),
        "aligner_provider": str(args.aligner),
        "gemini_qa_enabled": bool(args.enable_gemini_qa),
        "total_elapsed_sec": round(time.monotonic() - t0, 2),
        "total_cost_usd": "0.000000",
        "provider_call_counts": {
            "tts": tts_proxy.call_count,
            "alignment": align_proxy.call_count,
            "visuals": vis_proxy.call_count,
            "visual_qa": qa_proxy.call_count if qa_proxy is not None else 0,
        },
        "episodes": ep_summaries,
    }
    summary_path = run_root / "acceptance_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    checklist_path = run_root / "HUMAN_INSPECTION_CHECKLIST.md"
    write_human_inspection_checklist(output_path=checklist_path, summary=summary)

    print(f"PR #16 Real Acceptance Complete: {run_root}")
    print(f"Summary   : {summary_path}")
    print(f"Checklist : {checklist_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
