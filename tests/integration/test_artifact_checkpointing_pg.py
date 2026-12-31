"""PostgreSQL 16 + ObjectStorage + FFmpeg integration tests for Commit 4B.1 checkpointing."""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from media_platform.adapters.media import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)
from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.contracts import (
    AudioMixDirective,
    ProductionPackageV1,
    PublishMetadata,
    SceneDirective,
)
from media_platform.control.checkpoints import PostgresProductionCheckpointStore
from media_platform.db.models.core import Channel, ProductionRun, Workspace
from media_platform.db.session import session_scope
from media_platform.production import MediaProductionPipeline

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with PostgreSQL 16 and FFmpeg running to execute.",
    ),
]


def test_postgres_checkpoint_store_resumes_full_ffmpeg_pipeline_after_scratch_deletion(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    ws_id, ch_id, run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"ckpt-ws-{ws_id.hex[:8]}", name="Ckpt WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="ch1", name="Ch1"))
        session.flush()
        session.add(
            ProductionRun(id=run_id, workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION")
        )

    store = LocalObjectStorageAdapter(root_dir=tmp_path / "obj_store")
    store.ensure_bucket()
    ckpt_store = PostgresProductionCheckpointStore(
        session_factory=pg_session_factory,
        storage=store,
    )

    tts_calls = 0
    vis_calls = 0
    bgm_calls = 0

    class _CountingTTS(SyntheticTTSAdapter):
        def synthesize(self, *, text: str, voice_id: str, output_path: Path) -> Any:
            nonlocal tts_calls
            tts_calls += 1
            return super().synthesize(text=text, voice_id=voice_id, output_path=output_path)

    class _CountingVisuals(SyntheticVisualAdapter):
        def generate_scene_visual(self, **kwargs: Any) -> Any:
            nonlocal vis_calls
            vis_calls += 1
            return super().generate_scene_visual(**kwargs)

    class _CountingBGM(SyntheticBGMAdapter):
        def generate_bgm(self, *, mood: str, duration_sec: float, output_path: Path) -> Any:
            nonlocal bgm_calls
            bgm_calls += 1
            return super().generate_bgm(mood=mood, duration_sec=duration_sec, output_path=output_path)

    pkg = ProductionPackageV1(
        workspace_id=ws_id,
        channel_id=ch_id,
        engine_type="FICTION",
        source_reference_id="ckpt:ep-001",
        hook_text="The cellar phone rang twice.",
        scenes=(
            SceneDirective(
                scene_index=0,
                narration_text="Scene zero narration for checkpoint test.",
                visual_prompt="Dark concrete basement room with rotary phone.",
                min_duration_sec=2.0,
            ),
            SceneDirective(
                scene_index=1,
                narration_text="Scene one narration for checkpoint test.",
                visual_prompt="Wooden staircase casting shadows on floor.",
                min_duration_sec=2.0,
            ),
        ),
        audio_mix=AudioMixDirective(voice_id="kokoro_af_heart"),
        publish_metadata=PublishMetadata(title="Checkpoint Resume E2E"),
    )

    pipe = MediaProductionPipeline(
        tts=_CountingTTS(),
        aligner=ProportionalAlignmentAdapter(),
        visuals=_CountingVisuals(),
        bgm=_CountingBGM(),
        storage=store,
        checkpoint_store=ckpt_store,
        allow_placeholder_visuals=True,
    )

    work1 = tmp_path / "run_attempt_1"
    res1 = pipe.produce_package(
        package=pkg,
        production_run_id=run_id,
        work_dir=work1,
        prefer_qsv=False,
    )
    assert tts_calls == 2
    assert vis_calls == 2
    assert bgm_calls == 1

    # Delete scratch directory completely and retry the exact same production_run_id
    shutil.rmtree(work1)

    work2 = tmp_path / "run_attempt_2"
    res2 = pipe.produce_package(
        package=pkg,
        production_run_id=run_id,
        work_dir=work2,
        prefer_qsv=False,
    )
    # Zero repeated TTS, Visual, or BGM provider calls on identical retry!
    assert tts_calls == 2
    assert vis_calls == 2
    assert bgm_calls == 1
    assert res2.final_video_ref.sha256_hash == res1.final_video_ref.sha256_hash
    assert res2.qa_report.passed is True
