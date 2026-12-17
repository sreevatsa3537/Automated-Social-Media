"""Isolated PostgreSQL 16 test fixtures for integration tests."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from media_platform.db.session import create_db_engine, create_session_factory, dispose_all_engines


def get_test_database_url() -> str:
    """Resolve dedicated TEST_DATABASE_URL (never silently mutates dev DB outside CI)."""
    test_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if test_url:
        return test_url

    if os.environ.get("CI") == "true" or os.environ.get("ALLOW_DEV_DB_INTEGRATION_TESTS") == "1":
        dev_url = os.environ.get("DATABASE_URL", "").strip()
        if dev_url:
            return dev_url

    pytest.skip(
        "Set TEST_DATABASE_URL (or ALLOW_DEV_DB_INTEGRATION_TESTS=1) "
        "to run PostgreSQL integration tests."
    )


def _truncate_all_tables(engine: Engine) -> None:
    tables = (
        "story_timeline_events, character_knowledge_states, story_facts, "
        "story_episodes, story_characters, story_series, "
        "audit_events, model_usage_ledger, approval_records, "
        "artifacts, jobs, production_runs, workers, channels, workspaces"
    )
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
def pg_engine() -> Iterator[Engine]:
    url = get_test_database_url()
    engine = create_db_engine(url)
    _truncate_all_tables(engine)
    try:
        yield engine
    finally:
        _truncate_all_tables(engine)
        engine.dispose()
        dispose_all_engines()


@pytest.fixture
def pg_session_factory(pg_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(pg_engine)
