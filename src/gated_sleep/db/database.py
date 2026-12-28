"""Synchronous SQLAlchemy engine and session management."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from gated_sleep.db.config import DatabaseSettings, load_database_settings

_default_engine: Engine | None = None
_default_session_factory: sessionmaker[Session] | None = None


def create_db_engine(
    database_url: str,
    *,
    echo: bool = False,
    pool_pre_ping: bool = True,
    prepare_threshold: int | None = None,
    engine_kwargs: dict[str, Any] | None = None,
) -> Engine:
    """Create a synchronous SQLAlchemy 2.x engine for PostgreSQL via Psycopg 3.

    For Supabase transaction-mode pooling (port 6543), pass
    ``prepare_threshold=0`` so Psycopg disables server-side prepared statements
    that cannot be shared safely across pooled connections.
    """
    kwargs: dict[str, Any] = dict(engine_kwargs or {})
    if prepare_threshold is not None:
        connect_args = dict(kwargs.pop("connect_args", {}))
        connect_args["prepare_threshold"] = prepare_threshold
        kwargs["connect_args"] = connect_args

    return create_engine(
        database_url,
        echo=echo,
        pool_pre_ping=pool_pre_ping,
        **kwargs,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a configured synchronous ``sessionmaker`` bound to ``engine``."""
    return sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
    )


def get_engine(settings: DatabaseSettings | None = None) -> Engine:
    """Return a lazily initialized process-wide SQLAlchemy engine."""
    global _default_engine
    if _default_engine is None:
        resolved = settings or load_database_settings()
        _default_engine = create_db_engine(
            resolved.database_url,
            echo=resolved.echo_sql,
            pool_pre_ping=resolved.pool_pre_ping,
        )
    return _default_engine


def get_session_factory(
    settings: DatabaseSettings | None = None,
) -> sessionmaker[Session]:
    """Return a lazily initialized process-wide session factory."""
    global _default_session_factory
    if _default_session_factory is None:
        _default_session_factory = create_session_factory(get_engine(settings))
    return _default_session_factory


def dispose_default_engine() -> None:
    """Dispose the cached default engine and clear cached factories."""
    global _default_engine, _default_session_factory
    if _default_engine is not None:
        _default_engine.dispose()
    _default_engine = None
    _default_session_factory = None


@contextmanager
def session_scope(
    session_factory: sessionmaker[Session] | None = None,
) -> Iterator[Session]:
    """Provide a transactional scope around a series of database operations.

    Commits when the block exits cleanly, rolls back on any exception, and
    always closes the session.
    """
    factory = session_factory or get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
