"""PostgreSQL 16 engine caching, timeouts, and transactional session helpers."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from media_platform.core.config import PlatformSettings, get_settings

_ENGINE_CACHE: dict[tuple[str, bool], Engine] = {}
_ENGINE_LOCK = threading.Lock()


def _engine_cache_key(database_url: str, echo: bool) -> tuple[str, bool]:
    """Hash raw DSN so database passwords are never retained as plain-text dict keys."""
    digest = hashlib.sha256(database_url.encode("utf-8")).hexdigest()
    return (digest, echo)


def create_db_engine(database_url: str, *, echo: bool = False) -> Engine:
    """Create a SQLAlchemy 2.0 PostgreSQL engine with pre-ping, pool recycle, and timeouts."""
    return create_engine(
        database_url,
        echo=echo,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        pool_timeout=15,
        pool_recycle=1800,
        connect_args={
            "connect_timeout": 10,
            "options": "-c lock_timeout=5000 -c statement_timeout=30000",
        },
    )


def get_cached_engine(database_url: str, *, echo: bool = False) -> Engine:
    """Return a cached Engine per hashed (database_url, echo) to prevent connection pool leaks."""
    cache_key = _engine_cache_key(database_url, echo)
    with _ENGINE_LOCK:
        engine = _ENGINE_CACHE.get(cache_key)
        if engine is None:
            engine = create_db_engine(database_url, echo=echo)
            _ENGINE_CACHE[cache_key] = engine
        return engine


def dispose_all_engines() -> None:
    """Dispose and clear all cached engines (called on shutdown or test teardown)."""
    with _ENGINE_LOCK:
        for engine in _ENGINE_CACHE.values():
            engine.dispose()
        _ENGINE_CACHE.clear()


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Return a non-expiring sessionmaker bound to the given engine."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_session_factory(settings: PlatformSettings | None = None) -> sessionmaker[Session]:
    """Build a session factory backed by the cached Engine for application settings."""
    cfg = settings or get_settings()
    engine = get_cached_engine(cfg.database_url.get_secret_value())
    return create_session_factory(engine)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide a transactional scope around a series of database operations."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
