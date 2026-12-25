"""Unit tests for ProductionDurationPolicy, cancellation, deterministic IDs, and bounded worker."""

from __future__ import annotations

import importlib.util
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts import (
    AssetManifestV1,
    AssetManifestV2,
    AudioMixDirective,
    ProductionPackageV1,
    PublishMetadata,
    SceneDirective,
    derive_deterministic_artifact_id,
)
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.production import (
    CancellationToken,
    MediaProductionPipeline,
    PlannedScene,
    ProductionCancelledError,
    ProductionDurationPolicy,
    SceneBuildPlan,
    ScenePlanner,
    resolve_scene_timings,
    run_cancellable_subprocess,
)
from media_platform.worker import (
    MediaRenderWorker,
    WorkerExecutionOutcome,
    WorkerHardwareProbe,
)

WORKER_CLI_PATH = Path(__file__).resolve().parents[3] / "scripts" / "run_media_worker.py"


def _load_worker_cli_module() -> Any:
    spec = importlib.util.spec_from_file_location("run_media_worker", WORKER_CLI_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_pkg(
    *,
    num_scenes: int = 2,
    min_dur: float = 2.0,
    narration: str = "Short tense line here.",
) -> ProductionPackageV1:
    scenes = tuple(
        SceneDirective(
            scene_index=i,
            narration_text=narration,
            visual_prompt=f"Noir frame {i}",
            camera_motion="zoom_in",
            transition_in="cut" if i == 0 else "fade",
            min_duration_sec=min_dur,
        )
        for i in range(num_scenes)
    )
    return ProductionPackageV1(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        engine_type="FICTION",
        source_reference_id="policy-test:ep-001",
        hook_text="Hook line.",
        scenes=scenes,
        audio_mix=AudioMixDirective(voice_id="kokoro_af_heart", subtitle_margin_v=440),
        publish_metadata=PublishMetadata(title="Policy Test Short"),
    )


def test_duration_policy_preflight_post_tts_boundary_destination_and_manual_plan() -> None:
    policy = ProductionDurationPolicy(
        max_total_duration_sec=10.0,
        max_scene_duration_sec=5.0,
        max_scene_count=4,
        destination_max_durations_sec={"tight_slot": 6.0},
    )

    # 1. Valid maximum-duration boundary equality (2 scenes x 5.0s == 10.0s)
    planner = ScenePlanner(duration_policy=policy)
    boundary_pkg = _build_pkg(num_scenes=2, min_dur=5.0)
    plan = planner.plan(boundary_pkg)
    slots, _, _, _ = resolve_scene_timings(
        plan,
        [4.75, 4.75],  # + 0.25 tail pad == exactly 5.0s each, total == 10.0s
        duration_policy=policy,
    )
    assert slots == [5.0, 5.0]

    # 2. Destination-specific limit rejects 10.0s package under "tight_slot" (6.0s cap)
    with pytest.raises(ValidationGateError, match="preflight"):
        planner.plan(boundary_pkg, destination="tight_slot")

    # 3. Preflight rejects estimated total duration overflow BEFORE TTS
    long_pkg = _build_pkg(num_scenes=3, min_dur=4.0)  # 12.0s > 10.0s
    with pytest.raises(ValidationGateError, match="estimated total duration"):
        planner.plan(long_pkg)

    # 4. Preflight rejects scene count overflow
    many_scenes_pkg = _build_pkg(num_scenes=5, min_dur=1.5)
    with pytest.raises(ValidationGateError, match="max_scene_count"):
        planner.plan(many_scenes_pkg)

    # 5. Actual post-TTS overflow rejected even when preflight passed (and manual SceneBuildPlan)
    manual_plan = SceneBuildPlan(
        workspace_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        source_reference_id="manual-plan",
        production_package_sha256="a" * 64,
        voice_id="v1",
        bgm_mood="dark",
        target_lufs=-14.0,
        subtitle_margin_v=440,
        scenes=(
            PlannedScene(
                scene_index=0,
                narration_text="Short text.",
                visual_prompt="Frame 0",
                camera_motion="static",
                transition_in="cut",
                min_duration_sec=2.0,
                transition_duration_sec=0.0,
            ),
            PlannedScene(
                scene_index=1,
                narration_text="Short text.",
                visual_prompt="Frame 1",
                camera_motion="static",
                transition_in="fade",
                min_duration_sec=2.0,
                transition_duration_sec=0.25,
            ),
        ),
    )
    with pytest.raises(ValidationGateError, match="actual slot duration"):
        resolve_scene_timings(manual_plan, [5.5, 2.0], duration_policy=policy)

    with pytest.raises(ValidationGateError, match="actual total duration"):
        resolve_scene_timings(
            manual_plan,
            [4.5, 4.5],  # +0.25 pad -> 4.75 + 4.75 = 9.5 (ok) vs tight_slot (6.0)
            duration_policy=policy,
            destination="tight_slot",
        )


def test_pipeline_stops_before_visuals_on_post_tts_duration_overflow_and_on_cancellation(
    tmp_path: Path,
) -> None:
    visual_calls = 0

    class _CountingVisuals(SyntheticVisualAdapter):
        def generate_scene_visual(self, **kwargs: Any) -> Any:
            nonlocal visual_calls
            visual_calls += 1
            return super().generate_scene_visual(**kwargs)

    class _SlowTTS(SyntheticTTSAdapter):
        def synthesize(self, **kwargs: Any) -> Any:
            res = super().synthesize(**kwargs)
            return res.model_copy(update={"duration_sec": 7.5})

    store = LocalObjectStorageAdapter(root_dir=tmp_path / "store")
    store.ensure_bucket()
    strict_policy = ProductionDurationPolicy(
        max_total_duration_sec=10.0,
        max_scene_duration_sec=6.0,
    )
    pipeline = MediaProductionPipeline(
        tts=_SlowTTS(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=_CountingVisuals(),
        bgm=SyntheticBGMAdapter(),
        storage=store,
        duration_policy=strict_policy,
    )
    with pytest.raises(ValidationGateError, match="after TTS"):
        pipeline.produce_package(
            package=_build_pkg(num_scenes=2, min_dur=2.0),
            production_run_id=uuid.uuid4(),
            work_dir=tmp_path / "work_overflow",
        )
    assert visual_calls == 0

    # Cooperative cancellation between stages stops immediately before visuals
    token = CancellationToken()

    class _CancellingAligner(ProportionalAlignmentAdapter):
        def align(self, **kwargs: Any) -> Any:
            res = super().align(**kwargs)
            token.cancel("operator cancelled after alignment")
            return res

    cancel_pipeline = MediaProductionPipeline(
        tts=SyntheticTTSAdapter(),
        aligner=_CancellingAligner(),
        visuals=_CountingVisuals(),
        bgm=SyntheticBGMAdapter(),
        storage=store,
    )
    with pytest.raises(ProductionCancelledError, match="operator cancelled after alignment"):
        cancel_pipeline.produce_package(
            package=_build_pkg(num_scenes=2, min_dur=2.0),
            production_run_id=uuid.uuid4(),
            work_dir=tmp_path / "work_cancel",
            cancellation_token=token,
        )
    assert visual_calls == 0


def test_run_cancellable_subprocess_terminates_active_child_promptly() -> None:
    token = CancellationToken()

    def _trigger_cancel() -> None:
        threading.Event().wait(0.15)
        token.cancel("cancelled mid-subprocess")

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    with pytest.raises(ProductionCancelledError, match="cancelled mid-subprocess"):
        run_cancellable_subprocess(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout_sec=10.0,
            cancellation_token=token,
            stage="test_sleep",
        )
    t.join(timeout=2.0)


def test_deterministic_artifact_id_stability_and_separation() -> None:
    ws1, ws2 = uuid.uuid4(), uuid.uuid4()
    run1, run2 = uuid.uuid4(), uuid.uuid4()
    h1, h2 = "a" * 64, "b" * 64

    id_a = derive_deterministic_artifact_id(
        workspace_id=ws1, production_run_id=run1, role="final_video", slot="final", sha256_hash=h1
    )
    id_a_retry = derive_deterministic_artifact_id(
        workspace_id=ws1, production_run_id=run1, role="final_video", slot="final", sha256_hash=h1
    )
    assert id_a == id_a_retry

    # Different hash (rework revision), run, or workspace MUST produce distinct IDs
    assert id_a != derive_deterministic_artifact_id(
        workspace_id=ws1, production_run_id=run1, role="final_video", slot="final", sha256_hash=h2
    )
    assert id_a != derive_deterministic_artifact_id(
        workspace_id=ws1, production_run_id=run2, role="final_video", slot="final", sha256_hash=h1
    )
    assert id_a != derive_deterministic_artifact_id(
        workspace_id=ws2, production_run_id=run1, role="final_video", slot="final", sha256_hash=h1
    )

    # Confirm V1 and V2 schema versions remain distinct
    assert AssetManifestV1.model_fields["manifest_schema_version"].default == "1.0"
    assert AssetManifestV2.model_fields["manifest_schema_version"].default == "2.0"


def test_worker_run_forever_is_memory_bounded_across_many_jobs(tmp_path: Path) -> None:
    # Build a lightweight worker instance with stubbed run_once to simulate 500 continuous jobs
    worker = MediaRenderWorker(
        worker_id=uuid.uuid4(),
        bearer_token=SecretStr("a" * 40),
        session_factory=None,  # type: ignore[arg-type]
        job_queue=None,  # type: ignore[arg-type]
        worker_registry=None,  # type: ignore[arg-type]
        run_lifecycle=None,  # type: ignore[arg-type]
        pipeline=None,  # type: ignore[arg-type]
        scratch_dir=tmp_path,
    )

    counter = 0

    def _fake_run_once() -> WorkerExecutionOutcome:
        nonlocal counter
        counter += 1
        outcome_type = "SUCCEEDED" if counter % 5 != 0 else "CANCELLED"
        return WorkerExecutionOutcome(
            job_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            production_run_id=uuid.uuid4(),
            fencing_token=counter,
            outcome=outcome_type,  # type: ignore[arg-type]
        )

    worker.run_once = _fake_run_once  # type: ignore[method-assign]

    stop_event = threading.Event()
    summary = worker.run_forever(
        stop_event=stop_event,
        poll_interval_seconds=0.01,
        max_jobs=500,
        max_retained_outcomes=20,
    )
    assert summary.total_processed == 500
    assert summary.succeeded_count == 400
    assert summary.cancelled_count == 100
    assert len(summary.recent_outcomes) == 20
    assert summary.recent_outcomes[-1].fencing_token == 500


def test_local_worker_cli_enforces_paired_credentials_and_capability_trust() -> None:
    mod = _load_worker_cli_module()

    # Supplying only one of --worker-id or --worker-token fails closed
    with pytest.raises(ValidationGateError, match="must be provided together"):
        mod.validate_worker_cli_credentials(
            worker_id_raw=str(uuid.uuid4()),
            worker_token_raw="",
        )
    with pytest.raises(ValidationGateError, match="must be provided together"):
        mod.validate_worker_cli_credentials(
            worker_id_raw="",
            worker_token_raw="some-token-value",
        )

    probe = WorkerHardwareProbe(
        hostname="dev-laptop",
        os_platform="windows-11",
        declared_capabilities=("ffmpeg_cpu", "ffmpeg_qsv"),
        ffmpeg_available=True,
        ffprobe_available=True,
        qsv_live_ok=True,
        free_disk_gb=50.0,
        cpu_count=16,
        hardware_specs={},
    )

    class _FakeRegistry:
        def __init__(self) -> None:
            self.registered_caps: list[list[str]] = []
            self.promoted_caps: list[list[str]] = []

        def register_worker(self, **kwargs: Any) -> Any:
            self.registered_caps.append(list(kwargs["capabilities"]))
            wid = uuid.uuid4()

            class _W:
                worker_id = wid

            class _Reg:
                worker = _W()
                bearer_token = SecretStr("t" * 40)

            return _Reg()

        def update_capabilities(self, **kwargs: Any) -> None:
            self.promoted_caps.append(list(kwargs["capabilities"]))

    # Default local registration does NOT promote probed capabilities
    fake_reg = _FakeRegistry()
    mod.register_or_resolve_local_worker(
        worker_registry=fake_reg,
        probe=probe,
        app_env="development",
        trust_local_probe=False,
    )
    assert fake_reg.registered_caps == [[]]
    assert fake_reg.promoted_caps == []

    # Opt-in --trust-local-probe is forbidden outside development
    with pytest.raises(SecurityViolationError, match="strictly forbidden"):
        mod.register_or_resolve_local_worker(
            worker_registry=fake_reg,
            probe=probe,
            app_env="production",
            trust_local_probe=True,
        )

    # Opt-in --trust-local-probe in development registers empty then explicitly promotes
    fake_reg2 = _FakeRegistry()
    mod.register_or_resolve_local_worker(
        worker_registry=fake_reg2,
        probe=probe,
        app_env="development",
        trust_local_probe=True,
    )
    assert fake_reg2.registered_caps == [[]]
    assert fake_reg2.promoted_caps == [["ffmpeg_cpu", "ffmpeg_qsv"]]
