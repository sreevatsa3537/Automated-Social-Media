"""PostgreSQL 16 + ObjectStorage integration tests for Commit 4A.2 visual reference resolver."""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from media_platform.adapters.storage import LocalObjectStorageAdapter
from media_platform.control.visual_references import PostgresVisualReferenceResolver
from media_platform.db.models.core import Artifact, Channel, ProductionRun, Workspace
from media_platform.db.session import session_scope
from media_platform.ports.storage import build_content_addressed_key

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with PostgreSQL 16 running to execute.",
    ),
]


def test_postgres_visual_reference_resolver_enforces_workspace_hash_and_series_bounds(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    ws1, ws2 = uuid.uuid4(), uuid.uuid4()
    ch1, ch2 = uuid.uuid4(), uuid.uuid4()
    run1, run2 = uuid.uuid4(), uuid.uuid4()

    store = LocalObjectStorageAdapter(root_dir=tmp_path / "store")
    store.ensure_bucket()

    good_img = tmp_path / "ep1_scene0.png"
    good_bytes = b"\x89PNG\r\n\x1a\n" + b"G" * 200
    good_img.write_bytes(good_bytes)
    good_sha = hashlib.sha256(good_bytes).hexdigest()
    good_key = build_content_addressed_key(
        workspace_id=ws1, artifact_type="scene_visual", sha256_hash=good_sha, extension="png"
    )
    good_ref = store.upload_file_verified(good_img, good_key, content_type="image/png")

    other_ws_img = tmp_path / "ws2_scene0.png"
    other_bytes = b"\x89PNG\r\n\x1a\n" + b"X" * 200
    other_ws_img.write_bytes(other_bytes)
    other_sha = hashlib.sha256(other_bytes).hexdigest()
    other_key = build_content_addressed_key(
        workspace_id=ws2, artifact_type="scene_visual", sha256_hash=other_sha, extension="png"
    )
    other_ref = store.upload_file_verified(other_ws_img, other_key, content_type="image/png")

    good_art_id = uuid.uuid4()
    corrupt_art_id = uuid.uuid4()
    other_ws_art_id = uuid.uuid4()
    future_ep_art_id = uuid.uuid4()

    with session_scope(pg_session_factory) as session:
        session.add_all(
            [
                Workspace(id=ws1, slug=f"ref-ws1-{ws1.hex[:8]}", name="Ref WS1"),
                Workspace(id=ws2, slug=f"ref-ws2-{ws2.hex[:8]}", name="Ref WS2"),
            ]
        )
        session.flush()
        session.add_all(
            [
                Channel(id=ch1, workspace_id=ws1, slug="ch1", name="Ch1"),
                Channel(id=ch2, workspace_id=ws2, slug="ch2", name="Ch2"),
            ]
        )
        session.flush()
        session.add_all(
            [
                ProductionRun(id=run1, workspace_id=ws1, channel_id=ch1, engine_type="FICTION"),
                ProductionRun(id=run2, workspace_id=ws2, channel_id=ch2, engine_type="FICTION"),
            ]
        )
        session.flush()
        session.add_all(
            [
                Artifact(
                    id=good_art_id,
                    workspace_id=ws1,
                    production_run_id=run1,
                    artifact_type="scene_visual",
                    storage_uri=good_ref.storage_uri,
                    sha256_hash=good_sha,
                    byte_size=len(good_bytes),
                    provenance_metadata={
                        "object_key": good_ref.object_key,
                        "series_slug": "cellar-line",
                        "episode_number": 1,
                        "scene_index": 0,
                        "location_id": "abandoned_basement",
                        "environment_type": "interior",
                        "time_of_day": "night",
                        "characters_present": ["Mara"],
                        "wardrobe_anchors": {"Mara": "damp charcoal raincoat"},
                        "prop_states": {"rotary_telephone": "handset lifted"},
                    },
                ),
                Artifact(
                    id=corrupt_art_id,
                    workspace_id=ws1,
                    production_run_id=run1,
                    artifact_type="scene_visual",
                    storage_uri=good_ref.storage_uri,
                    sha256_hash="0" * 64,  # Mismatches stored blob -> must be rejected
                    byte_size=len(good_bytes),
                    provenance_metadata={
                        "object_key": good_ref.object_key,
                        "series_slug": "cellar-line",
                        "episode_number": 1,
                        "scene_index": 1,
                    },
                ),
                Artifact(
                    id=future_ep_art_id,
                    workspace_id=ws1,
                    production_run_id=run1,
                    artifact_type="scene_visual",
                    storage_uri=good_ref.storage_uri,
                    sha256_hash=good_sha,
                    byte_size=len(good_bytes),
                    provenance_metadata={
                        "object_key": good_ref.object_key,
                        "series_slug": "cellar-line",
                        "episode_number": 3,
                        "scene_index": 0,
                    },
                ),
                Artifact(
                    id=other_ws_art_id,
                    workspace_id=ws2,
                    production_run_id=run2,
                    artifact_type="scene_visual",
                    storage_uri=other_ref.storage_uri,
                    sha256_hash=other_sha,
                    byte_size=len(other_bytes),
                    provenance_metadata={
                        "object_key": other_ref.object_key,
                        "series_slug": "cellar-line",
                        "episode_number": 1,
                        "scene_index": 0,
                    },
                ),
            ]
        )

    resolver = PostgresVisualReferenceResolver(
        session_factory=pg_session_factory,
        storage=store,
    )
    resolved = resolver.resolve_reference_artifacts(
        workspace_id=ws1,
        reference_asset_ids=(
            str(good_art_id),
            str(corrupt_art_id),
            str(other_ws_art_id),
            str(future_ep_art_id),
            str(uuid.uuid4()),  # Unknown UUID
            "/etc/passwd",  # Arbitrary path rejected
            "../secret.png",  # Traversal rejected
        ),
        destination_dir=tmp_path / "resolved_refs",
        series_slug="cellar-line",
        max_episode_number=2,
    )
    assert len(resolved) == 1
    cand = resolved[0]
    assert cand.reference_id == str(good_art_id)
    assert cand.sha256_hash == good_sha
    assert cand.image_path.is_file()
    assert cand.location_id == "abandoned_basement"
    assert cand.prop_states == {"rotary_telephone": "handset lifted"}
