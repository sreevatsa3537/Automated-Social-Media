"""PostgreSQL 16 integration tests for Migration 004, reconnect persistence & immutable runs."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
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
    NarratorVoiceConfig,
    ProductionPackageV2,
    PublishMetadata,
    SceneDirectiveV2,
    VisualContinuitySpec,
)
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.runs import ProductionRunLifecycleService
from media_platform.control.workers import WorkerRegistryService
from media_platform.db.models.core import Channel, ProductionRunStatus, Workspace
from media_platform.db.models.fiction import CharacterRole, FactCategory, StoryEpisode, StorySeries
from media_platform.db.session import (
    create_db_engine,
    create_session_factory,
    dispose_all_engines,
    session_scope,
)
from media_platform.engines.fiction import (
    CharacterProfile,
    EpisodeOutline,
    PostgresStoryBibleRepository,
    SeasonArcPlan,
    StoryFactSpec,
)
from media_platform.ports.queue import LeasedJob
from media_platform.production import FILM_DURATION_POLICY, MediaProductionPipeline
from media_platform.worker import RENDER_SHORT_JOB_TYPE, MediaRenderWorker

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with PostgreSQL 16 running to execute.",
    ),
]


def _sample_bible(*, location: str = "cellar_storage_room") -> VisualContinuitySpec:
    return VisualContinuitySpec(
        primary_location_id=location,
        primary_location_description="Windowless concrete cellar with iron exit door",
        environment_type="interior",
        time_of_day="night",
        lighting_palette="deep charcoal shadows, single cold LED beam",
        color_grade="desaturated slate noir",
        cinematic_style_anchor="enclosed psychological thriller",
        forbidden_visual_elements=("daylight", "exterior of house"),
        series_visual_seed=9102,
    )


def test_migration_004_persistence_reconnect_hydration_constraints_and_immutable_run_snapshot(
    pg_engine: Engine,
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    db_url = pg_engine.url.render_as_string(hide_password=False)
    ws_id, ch_id = uuid.uuid4(), uuid.uuid4()
    with session_scope(pg_session_factory) as session:
        session.add(Workspace(id=ws_id, slug=f"m4-{ws_id.hex[:8]}", name="M4 WS"))
        session.flush()
        session.add(Channel(id=ch_id, workspace_id=ws_id, slug="thriller", name="Thriller"))

    repo = PostgresStoryBibleRepository(pg_session_factory)
    ep1_override = _sample_bible(location="boiler_sublevel")
    arc = SeasonArcPlan(
        series_slug="midnight-cellar",
        series_title="Midnight Cellar",
        premise="An acoustic engineer locked in her cellar decodes a live tape to escape.",
        tone_guide="Grounded claustrophobic thriller.",
        characters=(
            CharacterProfile(
                name="Maya",
                role=CharacterRole.PROTAGONIST,
                visual_signature="Charcoal coat and handheld recorder",
            ),
        ),
        initial_facts=(
            StoryFactSpec(
                fact_key="spare_key_missing",
                summary="The spare cellar padlock key was stolen.",
                category=FactCategory.CLUE,
            ),
        ),
        episodes=(
            EpisodeOutline(
                episode_number=1,
                title="Ep 1: The Hum",
                synopsis="Maya traces the sixty-hertz hum inside the cellar.",
                hook_premise="The cassette deck starts on its own at 2:14 AM.",
                cliffhanger_hook="The lock turns from inside.",
                featured_characters=("Maya",),
                target_duration_sec=90,
                visual_continuity_override=ep1_override,
            ),
        ),
        narrator_tts_provider="voicestudio",
        narrator_tts_model="omnivoice-gguf",
        narrator_voice_profile_id="prof_cellar_narrator",
        voice_seed=5150,
        voice_instructions="calm low narration",
        visual_continuity=_sample_bible(),
        max_film_duration_sec=240,
    )
    series_id = repo.create_series_from_arc(workspace_id=ws_id, channel_id=ch_id, arc=arc)

    # 1. Legacy series without narrator/visual continuity loads cleanly with safe defaults
    legacy_arc = arc.model_copy(
        update={
            "series_slug": "legacy-series",
            "narrator_tts_provider": None,
            "narrator_tts_model": None,
            "narrator_voice_profile_id": None,
            "voice_seed": None,
            "voice_instructions": "",
            "visual_continuity": None,
            "max_film_duration_sec": 300,
        }
    )
    legacy_id = repo.create_series_from_arc(workspace_id=ws_id, channel_id=ch_id, arc=legacy_arc)
    legacy_snap = repo.load_snapshot(workspace_id=ws_id, series_id=legacy_id, up_to_episode=0)
    assert legacy_snap.narrator_voice_profile_id is None
    assert legacy_snap.visual_continuity is None
    assert legacy_snap.max_film_duration_sec == 300

    # 2. Update series settings, disconnect completely, reconnect, and verify exact persistence
    repo.update_series_production_settings(
        workspace_id=ws_id,
        series_id=series_id,
        narrator_voice_profile_id="prof_cellar_narrator_v2",
        max_film_duration_sec=180,
    )
    dispose_all_engines()
    fresh_engine = create_db_engine(db_url)
    try:
        fresh_factory = create_session_factory(fresh_engine)
        fresh_repo = PostgresStoryBibleRepository(fresh_factory)
        reconnected = fresh_repo.load_snapshot(
            workspace_id=ws_id, series_id=series_id, up_to_episode=0
        )
        assert reconnected.narrator_tts_provider == "voicestudio"
        assert reconnected.narrator_tts_model == "omnivoice-gguf"
        assert reconnected.narrator_voice_profile_id == "prof_cellar_narrator_v2"
        assert reconnected.voice_seed == 5150
        assert reconnected.voice_instructions == "calm low narration"
        assert reconnected.max_film_duration_sec == 180
        assert reconnected.visual_continuity == _sample_bible()
        assert reconnected.outlines[1].target_duration_sec == 90
        assert reconnected.outlines[1].visual_continuity_override == ep1_override

        # 3. Database CHECK constraints reject durations outside 1..300
        with pytest.raises(IntegrityError), session_scope(fresh_factory) as session:
            session.add(
                StorySeries(
                    workspace_id=ws_id,
                    channel_id=ch_id,
                    slug="invalid-dur-series",
                    title="Too Long",
                    premise="Exceeds 300s hard cap.",
                    max_film_duration_sec=301,
                )
            )
        with pytest.raises(IntegrityError), session_scope(fresh_factory) as session:
            session.add(
                StoryEpisode(
                    workspace_id=ws_id,
                    series_id=series_id,
                    episode_number=9,
                    title="Too Long Ep",
                    synopsis="Exceeds 300s target cap.",
                    hook_premise="Hook.",
                    target_duration_sec=301,
                )
            )

        # 4. Queued ProductionRun retains its immutable ProductionPackageV2 snapshot even after
        #    series settings are mutated afterwards.
        runs = ProductionRunLifecycleService(fresh_factory)
        run_snap = runs.create_run(
            workspace_id=ws_id, channel_id=ch_id, engine_type="FICTION", actor="sched"
        )
        pkg_v2 = ProductionPackageV2(
            workspace_id=ws_id,
            channel_id=ch_id,
            engine_type="FICTION",
            source_reference_id="midnight-cellar:ep-001",
            hook_text="The cassette deck clicked on.",
            scenes=(
                SceneDirectiveV2(
                    scene_index=0,
                    narration_text="The cassette deck clicked on in the dark cellar.",
                    visual_prompt="Cassette deck glowing red in concrete basement",
                    min_duration_sec=3.0,
                ),
            ),
            audio_mix=AudioMixDirective(voice_id="prof_cellar_narrator_v2"),
            narrator=NarratorVoiceConfig(
                tts_provider="voicestudio",
                tts_model="omnivoice-gguf",
                voice_profile_id="prof_cellar_narrator_v2",
                voice_seed=5150,
            ),
            visual_continuity=_sample_bible(),
            target_duration_sec=60,
            max_film_duration_sec=180,
            publish_metadata=PublishMetadata(title="Immutable Snapshot Run"),
        )
        runs.transition_run(
            workspace_id=ws_id,
            production_run_id=run_snap.production_run_id,
            target_status=ProductionRunStatus.SCRIPTING,
            actor="engine",
            production_package=pkg_v2.model_dump(mode="json"),
        )

        # Mutate series narrator AFTER queueing the run
        fresh_repo.update_series_production_settings(
            workspace_id=ws_id,
            series_id=series_id,
            narrator_voice_profile_id="prof_different_future_voice",
            max_film_duration_sec=60,
        )

        # Worker loads the exact immutable ProductionPackageV2 captured on the run
        reg = WorkerRegistryService(fresh_factory).register_worker(
            hostname="m4-worker",
            os_platform="linux",
            app_version="0.1.0",
            capabilities=["ffmpeg_cpu"],
            actor="operator",
        )
        store = LocalObjectStorageAdapter(root_dir=tmp_path / "store")
        store.ensure_bucket()
        pipe = MediaProductionPipeline(
            tts=SyntheticTTSAdapter(),
            aligner=ProportionalAlignmentAdapter(),
            visuals=SyntheticVisualAdapter(),
            bgm=SyntheticBGMAdapter(),
            storage=store,
            duration_policy=FILM_DURATION_POLICY,
            allow_placeholder_visuals=True,
        )
        worker = MediaRenderWorker(
            worker_id=reg.worker.worker_id,
            bearer_token=SecretStr(reg.bearer_token.get_secret_value()),
            session_factory=fresh_factory,
            job_queue=PostgresJobQueue(fresh_factory),
            worker_registry=WorkerRegistryService(fresh_factory),
            run_lifecycle=runs,
            pipeline=pipe,
            scratch_dir=tmp_path / "scratch",
        )
        leased = LeasedJob(
            job_id=uuid.uuid4(),
            workspace_id=ws_id,
            production_run_id=run_snap.production_run_id,
            job_type=RENDER_SHORT_JOB_TYPE,
            payload={},
            fencing_token=1,
            attempt_count=1,
            lease_expires_at=datetime.now(UTC) + timedelta(seconds=120),
        )
        loaded_pkg = worker._load_package_for_job(leased)
        assert isinstance(loaded_pkg, ProductionPackageV2)
        assert loaded_pkg.narrator.voice_profile_id == "prof_cellar_narrator_v2"
        assert loaded_pkg.max_film_duration_sec == 180

        # Confirm PostgreSQL alembic_version table is at 004
        with fresh_engine.connect() as conn:
            ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert ver == "004_continuity_voice_film_cap"
    finally:
        fresh_engine.dispose()
        dispose_all_engines()
