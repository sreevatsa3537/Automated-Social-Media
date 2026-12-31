"""Unit tests for PR #16 Commit 3: Multimodal LLM, Gemini Visual QA & Bounded Regeneration."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import uuid
from collections import deque
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, SecretStr, ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from media_platform.adapters.llm import (
    FileLLMCache,
    GeminiLLMProvider,
    OpenAICompatLLMProvider,
    StructuredLLMService,
)
from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
)
from media_platform.adapters.media.gemini_visual_qa import (
    GeminiShotPlanVisualQAReviewer,
    compute_video_sample_timestamps,
    detect_raster_mime_type,
    extract_video_review_frames,
    validate_free_visual_qa_profile,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts import (
    AudioMixDirective,
    CameraComposition,
    CharacterBlocking,
    NarratorVoiceConfig,
    ProductionPackageV1,
    ProductionPackageV2,
    PropPlacement,
    PublishMetadata,
    SceneDirective,
    SceneDirectiveV2,
    ShotContinuityRef,
    ShotPlan,
    ShotPlanBatch,
    ShotVisualConstraints,
    ShotVisualQAResult,
    SpatialRelationship,
    VisualContinuitySpec,
    VisualQACheckResult,
)
from media_platform.control.budget import InMemoryBudgetPolicyEnforcer
from media_platform.core.config import PlatformSettings
from media_platform.core.errors import (
    QuotaExceededError,
    SecurityViolationError,
    ValidationGateError,
)
from media_platform.ports.llm import (
    MAX_LLM_IMAGE_BYTES,
    LLMMediaInput,
    LLMRequest,
    ModelProfile,
    ModelProfileRegistry,
    StructuredGenerationResult,
)
from media_platform.ports.media import SceneVisualResult
from media_platform.production import (
    CancellationToken,
    MediaProductionPipeline,
    ProductionCancelledError,
    ScenePlanner,
    VisualAssetValidator,
)
from media_platform.production.visual_validation import (
    SceneVisualValidationReport,
    VisualValidationSummary,
)
from media_platform.runtime import PlatformContainer

_PNG_SAMPLE_A = b"\x89PNG\r\n\x1a\n" + b"A" * 200
_PNG_SAMPLE_B = b"\x89PNG\r\n\x1a\n" + b"B" * 200
_JPEG_SAMPLE = b"\xff\xd8\xff\xe0" + b"J" * 200


def _free_gemini_profile() -> ModelProfile:
    return ModelProfile(
        profile_name="gemini_free",
        provider="gemini",
        model_name="gemini-2.5-flash",
        is_paid_tier=False,
        input_cost_per_1m_usd=Decimal("0.000000"),
        output_cost_per_1m_usd=Decimal("0.000000"),
        max_output_tokens=2048,
        fallback_profiles=(),
    )


def _make_shot(scene_index: int = 0) -> ShotPlan:
    return ShotPlan(
        shot_id=f"cellar:ep001:s{scene_index:02d}:v1",
        episode_number=1,
        scene_index=scene_index,
        plan_version=1,
        script_beat_id=f"ep001_beat_{scene_index:02d}",
        narration_excerpt="Mara kneels beside the staircase reaching beneath it for the telephone.",
        dramatic_purpose="Show Mara discovering the ringing phone under the stairs.",
        required_visual_evidence="Mara kneeling beside stairs reaching toward rotary telephone",
        environment_layout="Abandoned concrete basement with wooden staircase and alcove.",
        character_blocking=(
            CharacterBlocking(
                character_id="Mara",
                position_in_scene="left foreground beside bottom stair riser",
                body_orientation="angled toward stairwell alcove",
                gaze_direction="looking down at rotary telephone",
                pose="kneeling",
                physical_action="reaching right hand beneath staircase toward telephone",
                interacting_with_props=("rotary_telephone",),
                wardrobe_anchor="damp charcoal raincoat",
            ),
        ),
        prop_placements=(
            PropPlacement(
                prop_id="rotary_telephone",
                spatial_location="concrete floor beneath wooden staircase",
                state="intact on floor",
                interaction_mode="reaching",
            ),
        ),
        spatial_relationships=(
            SpatialRelationship(
                subject_id="rotary_telephone",
                relation="beneath",
                object_id="wooden staircase",
                coordinate_frame="SCENE",
            ),
            SpatialRelationship(
                subject_id="Mara",
                relation="reaching_towards",
                object_id="rotary_telephone",
                coordinate_frame="SCENE",
            ),
        ),
        camera=CameraComposition(
            shot_size="medium",
            camera_angle="low_angle",
            camera_position="low tripod right of doorway",
            subject_framing="Mara left third, telephone lower right",
            midground="Mara kneeling and reaching beneath stairs",
            focus_hierarchy="sharp on hand and telephone",
            camera_motion="zoom_in",
        ),
        constraints=ShotVisualConstraints(
            required_visible_details=("wooden staircase", "rotary telephone on floor"),
            negative_constraints=("telephone on table", "daylight"),
            lighting_requirements="cold handheld LED flashlight beam",
            environmental_requirements="windowless concrete basement",
        ),
        continuity=ShotContinuityRef(
            location_id="abandoned_basement",
            environment_type="interior",
            time_of_day="night",
        ),
    )


def _make_visual(path: Path, data: bytes, *, scene_index: int = 0) -> SceneVisualResult:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return SceneVisualResult(
        scene_index=scene_index,
        image_path=path,
        media_type="image",
        width=576,
        height=1024,
        sha256_hash=hashlib.sha256(data).hexdigest(),
        source_provider="open_gen_ai_sd_cpp",
        model_id="dreamshaper",
        params_hash="a" * 64,
        prompt_used="compiled shot plan prompt",
        is_placeholder=False,
    )


class _DummyStructuredOutput(BaseModel):
    verdict: str


def test_multimodal_llm_media_input_cache_isolation_gemini_inlinedata_and_openai_reject(
    tmp_path: Path,
) -> None:
    # 1. Valid media input & magic-byte MIME validation
    img_a = LLMMediaInput.from_bytes(_PNG_SAMPLE_A, mime_type="image/png")
    img_b = LLMMediaInput.from_bytes(_PNG_SAMPLE_B, mime_type="image/png")
    assert detect_raster_mime_type(_PNG_SAMPLE_A) == "image/png"
    assert detect_raster_mime_type(_JPEG_SAMPLE) == "image/jpeg"
    with pytest.raises(ValidationGateError, match="Unsupported or corrupted"):
        detect_raster_mime_type(b"NOT_AN_IMAGE_AT_ALL")

    # Empty, oversized, or mismatched hash rejected
    with pytest.raises(ValueError, match="non-empty"):
        LLMMediaInput.from_bytes(b"", mime_type="image/png")
    with pytest.raises(ValidationError):
        LLMMediaInput.from_bytes(b"x" * (MAX_LLM_IMAGE_BYTES + 1), mime_type="image/png")
    with pytest.raises(ValidationError, match="sha256_hash"):
        LLMMediaInput(
            mime_type="image/png",
            data=_PNG_SAMPLE_A,
            sha256_hash="0" * 64,
            byte_size=len(_PNG_SAMPLE_A),
        )

    # 2. Different images yield different prompt_hash() & never collide in FileLLMCache
    prof = _free_gemini_profile()
    req_a = LLMRequest(
        profile=prof, system_prompt="sys", user_prompt="same prompt", media_inputs=(img_a,)
    )
    req_b = LLMRequest(
        profile=prof, system_prompt="sys", user_prompt="same prompt", media_inputs=(img_b,)
    )
    req_text = LLMRequest(profile=prof, system_prompt="sys", user_prompt="same prompt")
    assert req_a.prompt_hash() != req_b.prompt_hash()
    assert req_a.prompt_hash() != req_text.prompt_hash()

    # 3. GeminiLLMProvider sends real inlineData base64 bytes, header key, and tracks usage
    captured_bodies: list[dict[str, Any]] = []
    responses_text = deque(['{"verdict":"img_a_ok"}', '{"verdict":"img_b_ok"}'])

    def _gemini_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("x-goog-api-key") == "test-secret-key"
        captured_bodies.append(json.loads(req.content.decode()))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": responses_text.popleft()}]}}
                ],
                "usageMetadata": {"promptTokenCount": 310, "candidatesTokenCount": 40},
            },
        )

    gemini = GeminiLLMProvider(
        api_key=SecretStr("test-secret-key"),
        transport=httpx.MockTransport(_gemini_handler),
    )
    registry = ModelProfileRegistry({"gemini_free": prof})
    svc = StructuredLLMService(
        providers={"gemini": gemini},
        registry=registry,
        budget_enforcer=InMemoryBudgetPolicyEnforcer(allow_paid_inference=False),
        cache=FileLLMCache(tmp_path / "llm_cache"),
    )
    ws_id = uuid.uuid4()
    r1 = svc.generate_structured(
        workspace_id=ws_id,
        production_run_id=None,
        profile_name="gemini_free",
        response_model=_DummyStructuredOutput,
        system_prompt="sys",
        user_prompt="same prompt",
        media_inputs=(img_a,),
        use_cache=True,
    )
    r2 = svc.generate_structured(
        workspace_id=ws_id,
        production_run_id=None,
        profile_name="gemini_free",
        response_model=_DummyStructuredOutput,
        system_prompt="sys",
        user_prompt="same prompt",
        media_inputs=(img_b,),
        use_cache=True,
    )
    assert r1.parsed.verdict == "img_a_ok"
    assert r2.parsed.verdict == "img_b_ok"
    assert r2.cache_hit is False
    assert r1.total_input_tokens == 310
    assert r1.total_output_tokens == 40
    parts = captured_bodies[0]["contents"][0]["parts"]
    assert parts[1]["inlineData"]["mimeType"] == "image/png"
    assert base64.b64decode(parts[1]["inlineData"]["data"]) == _PNG_SAMPLE_A

    # 4. OpenAICompatLLMProvider rejects multimodal media_inputs instead of dropping them
    oai = OpenAICompatLLMProvider(
        base_url="http://127.0.0.1:11434/v1",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
    )
    with pytest.raises(ValidationGateError, match="does not support multimodal"):
        oai.generate(req_a)


def test_gemini_visual_qa_reviewer_verdicts_profile_guards_and_quota_handling(
    tmp_path: Path,
) -> None:
    shot = _make_shot(0)
    vis = _make_visual(tmp_path / "scene_00.png", _PNG_SAMPLE_A, scene_index=0)
    ws_id = uuid.uuid4()

    # 1. Paid or fallback profile is rejected fail-closed
    bad_registry = ModelProfileRegistry(
        {
            "gemini_paid": ModelProfile(
                profile_name="gemini_paid",
                provider="gemini",
                model_name="gemini-2.5-flash",
                is_paid_tier=True,
                input_cost_per_1m_usd=Decimal("0.15"),
                output_cost_per_1m_usd=Decimal("0.60"),
            ),
            "gemini_with_fb": ModelProfile(
                profile_name="gemini_with_fb",
                provider="gemini",
                model_name="gemini-2.5-flash",
                is_paid_tier=False,
                fallback_profiles=("local_ollama",),
            ),
        }
    )
    with pytest.raises(SecurityViolationError, match="paid tier"):
        validate_free_visual_qa_profile(profile_name="gemini_paid", registry=bad_registry)
    with pytest.raises(SecurityViolationError, match="fallback profiles are forbidden"):
        validate_free_visual_qa_profile(profile_name="gemini_with_fb", registry=bad_registry)

    class _ScriptedMultimodalLLM:
        def __init__(self, outputs: list[dict[str, Any] | Exception]) -> None:
            self._q: deque[dict[str, Any] | Exception] = deque(outputs)
            self.seen_media_counts: list[int] = []

        def generate_structured[ModelT: BaseModel](
            self,
            *,
            workspace_id: uuid.UUID,
            production_run_id: uuid.UUID | None,
            profile_name: str,
            response_model: type[ModelT],
            system_prompt: str,
            user_prompt: str,
            max_repair_attempts: int = 2,
            use_cache: bool = True,
            temperature: float | None = None,
            max_output_tokens: int | None = None,
            media_inputs: Sequence[LLMMediaInput] = (),
        ) -> StructuredGenerationResult[ModelT]:
            _ = (
                workspace_id,
                production_run_id,
                system_prompt,
                user_prompt,
                max_repair_attempts,
                use_cache,
                temperature,
                max_output_tokens,
            )
            self.seen_media_counts.append(len(media_inputs))
            nxt = self._q.popleft()
            if isinstance(nxt, Exception):
                raise nxt
            return StructuredGenerationResult(
                parsed=response_model.model_validate(nxt),
                profile_name=profile_name,
                provider="gemini",
                model_name="gemini-2.5-flash",
                cache_hit=False,
                attempts=1,
                repair_attempts=0,
                total_input_tokens=300,
                total_output_tokens=120,
                total_latency_ms=80,
                total_cost_usd=Decimal("0.000000"),
            )

    def _chk(
        cid: str,
        status: str,
        evidence: str = "Visible in frame",
    ) -> dict[str, Any]:
        return {
            "check_id": cid,
            "expected_condition": f"Expected {cid}",
            "observed_visual_evidence": evidence,
            "status": status,
            "confidence": 0.85,
            "explanation": f"Observed {cid}",
            "mandatory": True,
        }

    pass_payload = {
        "overall_status": "PASS",
        "confidence": 0.9,
        "checks": [
            _chk("character_presence", "PASS"),
            _chk("spatial_relationships", "PASS"),
            _chk("required_visible_evidence", "PASS"),
        ],
        "summary": "Mara kneels beside stairs reaching under them for the rotary phone.",
        "corrective_instructions": [],
    }
    fail_payload = {
        "overall_status": "FAIL",
        "confidence": 0.92,
        "checks": [
            _chk("character_position", "FAIL", "Mara is standing in doorway"),
            _chk("prop_spatial_position", "FAIL", "Telephone sits on a wooden table"),
            _chk("required_visible_evidence", "FAIL", "No reaching action visible"),
        ],
        "summary": "Mara is standing in doorway and telephone is on a table, not beneath stairs.",
        "corrective_instructions": [
            "Place Mara kneeling beside bottom stair riser reaching beneath wooden staircase.",
            "Place black rotary telephone on concrete floor directly beneath wooden staircase.",
        ],
    }
    uncertain_payload = {
        "overall_status": "PASS",  # Adjudicator must override to NEEDS_HUMAN_REVIEW!
        "confidence": 0.55,
        "checks": [
            _chk("spatial_relationships", "UNCERTAIN", "Hand occluded behind stair rail"),
            _chk("required_visible_evidence", "PASS"),
        ],
        "summary": "Reaching trajectory partially occluded by stair rail.",
        "corrective_instructions": [],
    }

    fake_llm = _ScriptedMultimodalLLM(
        [
            pass_payload,
            fail_payload,
            uncertain_payload,
            QuotaExceededError("HTTP 429 quota exceeded", context={"latency_ms": 35}),
            ValidationGateError("Malformed JSON output"),
        ]
    )
    reg = ModelProfileRegistry({"gemini_free": _free_gemini_profile()})
    reviewer = GeminiShotPlanVisualQAReviewer(llm=fake_llm, model_registry=reg)

    r_pass = reviewer.review_shot_visual(
        visual=vis,
        shot_plan=shot,
        narration_text="Mara kneels",
        workspace_id=ws_id,
        production_run_id=None,
    )
    assert r_pass.status == "PASS"
    assert r_pass.human_review_required is True
    assert r_pass.shot_plan_sha256 == shot.canonical_sha256()
    assert r_pass.visual_sha256 == vis.sha256_hash
    assert fake_llm.seen_media_counts[0] == 1

    r_fail = reviewer.review_shot_visual(
        visual=vis,
        shot_plan=shot,
        narration_text="Mara kneels",
        workspace_id=ws_id,
        production_run_id=None,
    )
    assert r_fail.status == "FAIL"
    assert len(r_fail.corrective_instructions) == 2

    r_uncertain = reviewer.review_shot_visual(
        visual=vis,
        shot_plan=shot,
        narration_text="Mara kneels",
        workspace_id=ws_id,
        production_run_id=None,
    )
    assert r_uncertain.status == "NEEDS_HUMAN_REVIEW"

    r_quota = reviewer.review_shot_visual(
        visual=vis,
        shot_plan=shot,
        narration_text="Mara kneels",
        workspace_id=ws_id,
        production_run_id=None,
    )
    assert r_quota.status == "UNVERIFIED"
    assert r_quota.human_review_required is True

    r_malformed = reviewer.review_shot_visual(
        visual=vis,
        shot_plan=shot,
        narration_text="Mara kneels",
        workspace_id=ws_id,
        production_run_id=None,
    )
    assert r_malformed.status == "UNVERIFIED"

    # Mismatched visual SHA-256 on disk fails closed
    tampered = vis.model_copy(update={"sha256_hash": "f" * 64})
    with pytest.raises(SecurityViolationError, match="SHA-256 mismatch"):
        reviewer.review_shot_visual(
            visual=tampered,
            shot_plan=shot,
            narration_text="Mara kneels",
            workspace_id=ws_id,
            production_run_id=None,
        )


def test_video_frame_extraction_timestamps_cleanup_and_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert compute_video_sample_timestamps(10.0) == (2.0, 5.0, 8.0)
    assert compute_video_sample_timestamps(0.4) == (0.2,)

    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"fake_mp4_bytes")
    created_dirs: list[Path] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        out_path = Path(cmd[-1])
        created_dirs.append(out_path.parent)
        out_path.write_bytes(_JPEG_SAMPLE)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("media_platform.adapters.media.gemini_visual_qa.subprocess.run", _fake_run)
    frames = extract_video_review_frames(video_path=vid, duration_sec=6.0)
    assert len(frames) == 3
    assert all(f.mime_type == "image/jpeg" for f in frames)
    assert all(not d.exists() for d in created_dirs)

    # Missing video fails cleanly
    with pytest.raises(ValidationGateError, match="not found"):
        extract_video_review_frames(video_path=tmp_path / "missing.mp4", duration_sec=4.0)

    # Cancellation stops extraction immediately
    tok = CancellationToken()
    tok.cancel("operator_cancelled")
    with pytest.raises(ProductionCancelledError):
        extract_video_review_frames(
            video_path=vid,
            duration_sec=6.0,
            cancellation_check=tok,
        )


def test_pipeline_bounded_regeneration_gate_hash_binding_and_runtime_wiring(
    tmp_path: Path,
) -> None:
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    s0, s1 = _make_shot(0), _make_shot(1)
    pkg = ProductionPackageV2(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="vqa:ep-001",
        hook_text="The phone rang beneath the stairs.",
        scenes=(
            SceneDirectiveV2(
                scene_index=0,
                narration_text="Mara kneels beside the wooden staircase reaching for the phone.",
                visual_prompt="Base prompt 0",
                min_duration_sec=2.5,
            ),
            SceneDirectiveV2(
                scene_index=1,
                narration_text="Her fingers brushed the dusty black rotary handset under the steps.",
                visual_prompt="Base prompt 1",
                min_duration_sec=2.5,
            ),
        ),
        audio_mix=AudioMixDirective(voice_id="prof_narrator_01"),
        narrator=NarratorVoiceConfig(
            tts_provider="voicestudio", voice_profile_id="prof_narrator_01"
        ),
        visual_continuity=VisualContinuitySpec(
            primary_location_id="abandoned_basement",
            primary_location_description="Concrete basement with wooden staircase",
            environment_type="interior",
            time_of_day="night",
            lighting_palette="deep charcoal",
            color_grade="noir",
            cinematic_style_anchor="thriller",
        ),
        shot_plan_batch=ShotPlanBatch(episode_number=1, shots=(s0, s1)),
        publish_metadata=PublishMetadata(title="Visual QA Bounded Gate Test"),
    )

    # ScenePlanner preserves exact immutable ShotPlan on PlannedScene
    plan = ScenePlanner().plan(pkg)
    assert plan.scenes[0].shot_plan == s0
    assert plan.scenes[1].shot_plan == s1

    class _CountingVisualGen:
        def __init__(self) -> None:
            self.calls_by_scene: dict[int, list[str]] = {0: [], 1: []}

        def generate_scene_visual(
            self,
            *,
            scene_index: int,
            visual_prompt: str,
            width: int,
            height: int,
            output_path: Path,
            narration_text: str = "",
            camera_motion: str = "static",
            target_duration_sec: float = 4.0,
            scene_context: str = "",
        ) -> SceneVisualResult:
            _ = (width, height, narration_text, camera_motion, target_duration_sec, scene_context)
            self.calls_by_scene.setdefault(scene_index, []).append(visual_prompt)
            attempt_num = len(self.calls_by_scene[scene_index])
            data = b"\x89PNG\r\n\x1a\n" + f"s{scene_index}_a{attempt_num}".encode() * 40
            return _make_visual(output_path, data, scene_index=scene_index)

    class _PassThroughValidator(VisualAssetValidator):
        def validate_scene_assets(self, **kwargs: Any) -> VisualValidationSummary:
            vlist = kwargs["visual_results"]
            reps = tuple(
                SceneVisualValidationReport(
                    scene_index=v.scene_index,
                    media_type=v.media_type,
                    source_provider=v.source_provider,
                    width=v.width,
                    height=v.height,
                    frames_sampled=1,
                    color_std=20.0,
                    horizontal_flat_ratio=0.1,
                    horizontal_edge_energy=10.0,
                    semantic_relevance_score=0.9,
                    relevance_evidence_source="prompt_echo_only",
                    pixel_semantics_verified=False,
                    passed=True,
                )
                for v in vlist
            )
            return VisualValidationSummary(
                passed=True,
                allow_placeholder_visuals=False,
                require_video_footage=False,
                scene_reports=reps,
            )

    class _ScriptedReviewer:
        def __init__(self, statuses_by_scene: dict[int, list[str]]) -> None:
            self._q = {k: deque(v) for k, v in statuses_by_scene.items()}

        def review_shot_visual(
            self,
            *,
            visual: SceneVisualResult,
            shot_plan: ShotPlan,
            narration_text: str,
            workspace_id: uuid.UUID,
            production_run_id: uuid.UUID | None,
            continuity_summary: str = "",
            cancellation_check: Any | None = None,
        ) -> ShotVisualQAResult:
            _ = (
                narration_text,
                workspace_id,
                production_run_id,
                continuity_summary,
                cancellation_check,
            )
            st = self._q[visual.scene_index].popleft()
            chk_st = "PASS" if st == "PASS" else ("FAIL" if st == "FAIL" else "UNCERTAIN")
            checks = (
                (
                    VisualQACheckResult(
                        check_id="required_visible_evidence",
                        expected_condition="Mara kneeling by stairs",
                        observed_visual_evidence=f"Observed status {st}",
                        status=chk_st,  # type: ignore[arg-type]
                        confidence=0.9,
                        explanation=f"Scene {visual.scene_index} -> {st}",
                    ),
                )
                if st != "UNVERIFIED"
                else ()
            )
            return ShotVisualQAResult(
                scene_index=visual.scene_index,
                shot_id=shot_plan.shot_id,
                shot_plan_sha256=shot_plan.canonical_sha256(),
                visual_sha256=visual.sha256_hash,
                reviewer_provider="gemini",
                model_id="gemini-2.5-flash",
                status=st,  # type: ignore[arg-type]
                confidence=0.9 if st != "UNVERIFIED" else None,
                checks=checks,
                summary=f"Scene {visual.scene_index} verdict {st}",
                corrective_instructions=(
                    ("Move telephone beneath staircase",) if st == "FAIL" else ()
                ),
                human_review_required=True,
                input_tokens=100,
                output_tokens=50,
                latency_ms=25,
            )

    store = LocalObjectStorageAdapter(root_dir=tmp_path / "store")
    store.ensure_bucket()

    # Case 1: Scene 0 fails twice then passes on attempt 2; Scene 1 passes immediately (never regens)
    vis_gen = _CountingVisualGen()
    pipe = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=vis_gen,
        bgm=SyntheticBGMAdapter(),
        storage=store,
        visual_validator=_PassThroughValidator(),
        shot_plan_qa_reviewer=_ScriptedReviewer({0: ["FAIL", "FAIL", "PASS"], 1: ["PASS"]}),
        max_visual_regenerations=2,
    )
    vis0, _, qa0, req0, *_ = pipe._generate_and_review_scene_visual(
        plan=plan,
        scene=plan.scenes[0],
        clip_dur=3.0,
        resolved_work=tmp_path / "w1",
        ws_id=ws_id,
        production_run_id=uuid.uuid4(),
        prior_scene_paths=[],
        supports_ref_img=False,
        cancellation_token=None,
    )
    _, _, qa1, req1, *_ = pipe._generate_and_review_scene_visual(
        plan=plan,
        scene=plan.scenes[1],
        clip_dur=3.0,
        resolved_work=tmp_path / "w1",
        ws_id=ws_id,
        production_run_id=uuid.uuid4(),
        prior_scene_paths=[vis0.asset_path],
        supports_ref_img=False,
        cancellation_token=None,
    )
    assert len(vis_gen.calls_by_scene[0]) == 3
    assert len(vis_gen.calls_by_scene[1]) == 1
    assert "Visual QA Correction" in vis_gen.calls_by_scene[0][1]
    assert qa0 is not None and qa0.status == "PASS" and qa0.regeneration_attempts == 2
    assert qa0.shot_plan_sha256 == s0.canonical_sha256()
    assert qa0.visual_sha256 == vis0.sha256_hash
    assert qa1 is not None and qa1.status == "PASS" and qa1.regeneration_attempts == 0
    assert req0 == 3 and req1 == 1

    # Case 2: All 3 attempts FAIL -> raises ValidationGateError blocking production
    fail_gen = _CountingVisualGen()
    fail_pipe = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=fail_gen,
        bgm=SyntheticBGMAdapter(),
        storage=store,
        visual_validator=_PassThroughValidator(),
        shot_plan_qa_reviewer=_ScriptedReviewer({0: ["FAIL", "FAIL", "FAIL"]}),
        max_visual_regenerations=2,
    )
    with pytest.raises(ValidationGateError, match="failed multimodal Visual QA"):
        fail_pipe._generate_and_review_scene_visual(
            plan=plan,
            scene=plan.scenes[0],
            clip_dur=3.0,
            resolved_work=tmp_path / "w2",
            ws_id=ws_id,
            production_run_id=uuid.uuid4(),
            prior_scene_paths=[],
            supports_ref_img=False,
            cancellation_token=None,
        )
    assert len(fail_gen.calls_by_scene[0]) == 3

    # Case 3: UNVERIFIED and NEEDS_HUMAN_REVIEW do NOT trigger regeneration loops
    for status_name in ("UNVERIFIED", "NEEDS_HUMAN_REVIEW"):
        g = _CountingVisualGen()
        p = MediaProductionPipeline(
            tts=SyntheticTTSAdapter(),
            aligner=ProportionalAlignmentAdapter(),
            visuals=g,
            bgm=SyntheticBGMAdapter(),
            storage=store,
            visual_validator=_PassThroughValidator(),
            shot_plan_qa_reviewer=_ScriptedReviewer({0: [status_name]}),
        )
        _, _, qa_out, *_ = p._generate_and_review_scene_visual(
            plan=plan,
            scene=plan.scenes[0],
            clip_dur=3.0,
            resolved_work=tmp_path / f"w_{status_name}",
            ws_id=ws_id,
            production_run_id=uuid.uuid4(),
            prior_scene_paths=[],
            supports_ref_img=False,
            cancellation_token=None,
        )
        assert len(g.calls_by_scene[0]) == 1
        assert qa_out is not None and qa_out.status == status_name
        assert qa_out.human_review_required is True

    # Case 4: PlatformContainer wires visual_qa_reviewer only when Gemini credentials exist
    repo_root = Path(__file__).resolve().parents[3]
    registry = ModelProfileRegistry.from_yaml(repo_root / "config" / "model_profiles.yaml")
    sf = sessionmaker(bind=create_engine("sqlite:///:memory:"))
    base_cfg = PlatformSettings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="development",
        database_url="postgresql+psycopg://user:pass@127.0.0.1:5432/media_test",
        storage_backend="local",
        local_storage_dir=tmp_path / "c_store",
        scratch_dir=tmp_path / "c_scratch",
        model_cache_dir=tmp_path / "c_cache",
        allow_paid_inference=False,
        daily_budget_usd=Decimal("0.00"),
        per_job_max_cost_usd=Decimal("0.00"),
    )
    c_no_key = PlatformContainer.from_settings(
        settings=base_cfg, session_factory=sf, model_registry=registry
    )
    assert c_no_key.visual_qa_reviewer is None

    c_with_key = PlatformContainer.from_settings(
        settings=base_cfg.model_copy(update={"gemini_api_key": SecretStr("AIzaFakeKey123456")}),
        session_factory=sf,
        model_registry=registry,
    )
    assert isinstance(c_with_key.visual_qa_reviewer, GeminiShotPlanVisualQAReviewer)
    assert c_with_key.visual_qa_reviewer.profile_name == "gemini_free"

    # Case 5: V1 package preserves legacy path (shot_plan is None)
    v1 = ProductionPackageV1(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="v1:compat",
        hook_text="Hook.",
        scenes=(SceneDirective(scene_index=0, narration_text="Line.", visual_prompt="Room"),),
        audio_mix=AudioMixDirective(voice_id="kokoro_af_heart"),
        publish_metadata=PublishMetadata(title="V1 Legacy"),
    )
    assert ScenePlanner().plan(v1).scenes[0].shot_plan is None
