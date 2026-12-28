"""Database configuration and PostgreSQL integration tests.

PostgreSQL integration tests run only when ``TEST_DATABASE_URL`` is explicitly
set so migrations are never accidentally run against ``DATABASE_URL`` or a
production database.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import configure_mappers

from gated_sleep.db import models as db_models
from gated_sleep.db.base import Base
from gated_sleep.db.config import (
    DatabaseConfigError,
    DatabaseSettings,
    load_database_settings,
)
from gated_sleep.db.database import (
    create_db_engine,
    create_session_factory,
    session_scope,
)
from gated_sleep.db.models import (
    AgentRow,
    AuditEventRow,
    EvidenceRow,
    MemoryRevisionRow,
    MemorySnapshotRow,
    SnapshotMemoryRow,
    UpdateOperationRow,
    UpdateRequestRow,
)

EXPECTED_TABLES = {
    "agents",
    "memory_snapshots",
    "memory_revisions",
    "snapshot_memories",
    "evidence",
    "update_requests",
    "update_operations",
    "audit_events",
}

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"


def _alembic_config(database_url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option(
        "sqlalchemy.url",
        database_url.replace("%", "%%"),
    )
    return cfg


def _test_database_url() -> str | None:
    raw = os.getenv("TEST_DATABASE_URL", "").strip()
    return raw or None


# ---------------------------------------------------------------------------
# Always-run unit tests (no database connection required)
# ---------------------------------------------------------------------------


def test_metadata_defines_all_expected_tables():
    configure_mappers()
    assert db_models.Base is Base
    assert set(Base.metadata.tables.keys()) == EXPECTED_TABLES


def test_load_database_settings_requires_env_var(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(DatabaseConfigError, match="DATABASE_URL"):
        load_database_settings(load_env_file=False)


def test_load_database_settings_rejects_non_psycopg_url(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://user:pass@localhost:5432/gated_sleep",
    )
    with pytest.raises(DatabaseConfigError, match=r"postgresql\+psycopg://"):
        load_database_settings(load_env_file=False)


def test_database_settings_repr_masks_credentials():
    settings = DatabaseSettings(
        database_url="postgresql+psycopg://postgres:super-secret@localhost:5432/db"
    )
    rendered = repr(settings)
    assert "super-secret" not in rendered
    assert "***" in rendered


def test_create_db_engine_passes_prepare_threshold_for_pooler():
    engine = create_db_engine(
        "postgresql+psycopg://postgres:pass@localhost:6543/postgres",
        prepare_threshold=0,
    )
    try:
        assert engine.dialect.name == "postgresql"
        assert engine.dialect.driver == "psycopg"
        assert engine.url.port == 6543
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# PostgreSQL integration tests (require TEST_DATABASE_URL)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def test_db_url() -> str:
    url = _test_database_url()
    if url is None:
        pytest.skip("TEST_DATABASE_URL is not set; skipping PostgreSQL integration tests.")
    if not url.startswith("postgresql+psycopg://"):
        pytest.fail("TEST_DATABASE_URL must use postgresql+psycopg://")
    return url


@pytest.fixture(scope="module")
def migrated_engine(test_db_url: str):
    cfg = _alembic_config(test_db_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")

    engine = create_db_engine(test_db_url)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def session_factory(migrated_engine):
    return create_session_factory(migrated_engine)


_TRUNCATE_ADVISORY_LOCK_ID = 7429103847291042


@pytest.fixture(autouse=True)
def _clean_tables(request):
    if "migrated_engine" not in request.fixturenames and "session_factory" not in request.fixturenames:
        yield
        return

    engine = request.getfixturevalue("migrated_engine")
    with engine.begin() as conn:
        conn.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": _TRUNCATE_ADVISORY_LOCK_ID},
        )
        conn.execute(
            text(
                "TRUNCATE TABLE "
                "audit_events, update_operations, update_requests, "
                "evidence, snapshot_memories, memory_revisions, "
                "memory_snapshots, agents "
                "RESTART IDENTITY CASCADE"
            )
        )
    yield


def test_postgres_connection(migrated_engine):
    with migrated_engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar_one() == 1


def test_migrations_create_tables_and_rls_without_policies(test_db_url: str, migrated_engine):
    inspector = inspect(migrated_engine)
    tables = set(inspector.get_table_names())
    assert EXPECTED_TABLES.issubset(tables)

    with migrated_engine.connect() as conn:
        rls_rows = conn.execute(
            text(
                """
                SELECT c.relname, c.relrowsecurity
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = current_schema()
                  AND c.relname = ANY(:table_names)
                """
            ),
            {"table_names": list(EXPECTED_TABLES)},
        ).all()
        assert len(rls_rows) == len(EXPECTED_TABLES)
        assert all(row.relrowsecurity is True for row in rls_rows)

        policy_count = conn.execute(
            text(
                """
                SELECT count(*)
                FROM pg_policies
                WHERE schemaname = current_schema()
                  AND tablename = ANY(:table_names)
                """
            ),
            {"table_names": list(EXPECTED_TABLES)},
        ).scalar_one()
        assert policy_count == 0

    cfg = _alembic_config(test_db_url)
    command.downgrade(cfg, "base")
    assert EXPECTED_TABLES.isdisjoint(set(inspect(migrated_engine).get_table_names()))
    command.upgrade(cfg, "head")
    assert EXPECTED_TABLES.issubset(set(inspect(migrated_engine).get_table_names()))


def test_foreign_key_constraints(session_factory):
    missing_agent_id = uuid.uuid4()
    with pytest.raises(IntegrityError):
        with session_scope(session_factory) as session:
            session.add(
                MemorySnapshotRow(
                    agent_id=missing_agent_id,
                    version="v1",
                )
            )

    agent_a = uuid.uuid4()
    agent_b = uuid.uuid4()
    request_b = uuid.uuid4()
    with session_scope(session_factory) as session:
        session.add_all(
            [
                AgentRow(agent_id=agent_a, current_memory_version="v1"),
                AgentRow(agent_id=agent_b, current_memory_version="v1"),
                UpdateRequestRow(
                    request_id=request_b,
                    agent_id=agent_b,
                    idempotency_key="req-b-1",
                    expected_memory_version="v1",
                    status="pending",
                ),
            ]
        )

    # Cross-agent audit event -> request reference must fail.
    with pytest.raises(IntegrityError):
        with session_scope(session_factory) as session:
            session.add(
                AuditEventRow(
                    agent_id=agent_a,
                    request_id=request_b,
                    event_type="cross_agent_attempt",
                )
            )


def test_unique_idempotency_key_per_agent(session_factory):
    agent_a = uuid.uuid4()
    agent_b = uuid.uuid4()

    with session_scope(session_factory) as session:
        session.add_all(
            [
                AgentRow(agent_id=agent_a, current_memory_version="v1"),
                AgentRow(agent_id=agent_b, current_memory_version="v1"),
            ]
        )

    with session_scope(session_factory) as session:
        session.add_all(
            [
                UpdateRequestRow(
                    agent_id=agent_a,
                    idempotency_key="same-key",
                    expected_memory_version="v1",
                    status="completed",
                    decision="commit",
                    resulting_memory_version="v2",
                ),
                UpdateRequestRow(
                    agent_id=agent_b,
                    idempotency_key="same-key",
                    expected_memory_version="v1",
                    status="pending",
                ),
            ]
        )

    with pytest.raises(IntegrityError):
        with session_scope(session_factory) as session:
            session.add(
                UpdateRequestRow(
                    agent_id=agent_a,
                    idempotency_key="same-key",
                    expected_memory_version="v2",
                    status="pending",
                )
            )


def test_historical_revision_preservation(session_factory):
    agent_id = uuid.uuid4()
    memory_id = uuid.uuid4()
    rev_1 = uuid.uuid4()
    rev_2 = uuid.uuid4()

    with session_scope(session_factory) as session:
        session.add(AgentRow(agent_id=agent_id, current_memory_version="v2"))
        session.add(
            EvidenceRow(
                agent_id=agent_id,
                evidence_type="conversation",
                content="Customer switched to quarterly billing.",
            )
        )
        session.add_all(
            [
                MemoryRevisionRow(
                    revision_id=rev_1,
                    agent_id=agent_id,
                    memory_id=memory_id,
                    subject="Customer",
                    predicate="billing_preference",
                    value="Monthly billing",
                    scope="General preference",
                    status="active",
                ),
                MemoryRevisionRow(
                    revision_id=rev_2,
                    agent_id=agent_id,
                    memory_id=memory_id,
                    subject="Customer",
                    predicate="billing_preference",
                    value="Quarterly billing",
                    scope="General preference",
                    status="active",
                ),
            ]
        )

    with session_scope(session_factory) as session:
        revisions = session.scalars(
            select(MemoryRevisionRow)
            .where(MemoryRevisionRow.memory_id == memory_id)
            .order_by(MemoryRevisionRow.created_at, MemoryRevisionRow.revision_id)
        ).all()

        assert len(revisions) == 2
        values_by_id = {row.revision_id: row.value for row in revisions}
        assert values_by_id[rev_1] == "Monthly billing"
        assert values_by_id[rev_2] == "Quarterly billing"


def test_snapshot_membership_and_revision_integrity(session_factory):
    agent_id = uuid.uuid4()
    memory_1 = uuid.uuid4()
    memory_2 = uuid.uuid4()
    rev_1a = uuid.uuid4()
    rev_1b = uuid.uuid4()
    snap_v1 = uuid.uuid4()
    snap_v2 = uuid.uuid4()

    with session_scope(session_factory) as session:
        session.add(AgentRow(agent_id=agent_id, current_memory_version="v2"))
        session.add_all(
            [
                MemorySnapshotRow(snapshot_id=snap_v1, agent_id=agent_id, version="v1"),
                MemorySnapshotRow(
                    snapshot_id=snap_v2,
                    agent_id=agent_id,
                    version="v2",
                    parent_version="v1",
                ),
                MemoryRevisionRow(
                    revision_id=rev_1a,
                    agent_id=agent_id,
                    memory_id=memory_1,
                    subject="Customer",
                    predicate="billing_preference",
                    value="Monthly",
                    scope="Global",
                    status="active",
                ),
                MemoryRevisionRow(
                    revision_id=rev_1b,
                    agent_id=agent_id,
                    memory_id=memory_1,
                    subject="Customer",
                    predicate="billing_preference",
                    value="Quarterly",
                    scope="Global",
                    status="active",
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                SnapshotMemoryRow(snapshot_id=snap_v1, memory_id=memory_1, revision_id=rev_1a),
                SnapshotMemoryRow(snapshot_id=snap_v2, memory_id=memory_1, revision_id=rev_1b),
            ]
        )

    # Duplicate memory_id inside the same snapshot must fail (PK: snapshot_id, memory_id).
    with pytest.raises(IntegrityError):
        with session_scope(session_factory) as session:
            session.add(
                SnapshotMemoryRow(snapshot_id=snap_v1, memory_id=memory_1, revision_id=rev_1b)
            )

    # Mismatched (revision_id, memory_id) pair must fail composite FK.
    with pytest.raises(IntegrityError):
        with session_scope(session_factory) as session:
            session.add(
                SnapshotMemoryRow(snapshot_id=snap_v1, memory_id=memory_2, revision_id=rev_1a)
            )


def test_update_operations_check_constraint(session_factory):
    agent_id = uuid.uuid4()
    request_id = uuid.uuid4()

    with session_scope(session_factory) as session:
        session.add(AgentRow(agent_id=agent_id, current_memory_version="v1"))
        session.add(
            UpdateRequestRow(
                request_id=request_id,
                agent_id=agent_id,
                idempotency_key="op-check",
                expected_memory_version="v1",
                status="pending",
            )
        )

    with session_scope(session_factory) as session:
        session.add(
            UpdateOperationRow(
                request_id=request_id,
                operation="create",
                new_memory_id=uuid.uuid4(),
            )
        )

    # CREATE with target_memory_id must fail DB check constraint.
    with pytest.raises(IntegrityError):
        with session_scope(session_factory) as session:
            session.add(
                UpdateOperationRow(
                    request_id=request_id,
                    operation="create",
                    target_memory_id=uuid.uuid4(),
                    new_memory_id=uuid.uuid4(),
                )
            )


def test_transaction_rollback(session_factory):
    agent_id = uuid.uuid4()

    with pytest.raises(RuntimeError, match="forced failure"):
        with session_scope(session_factory) as session:
            session.add(AgentRow(agent_id=agent_id, current_memory_version="v1"))
            session.flush()
            raise RuntimeError("forced failure")

    with session_scope(session_factory) as session:
        assert session.get(AgentRow, agent_id) is None


def test_optimistic_concurrency_rejection(session_factory):
    agent_id = uuid.uuid4()

    with session_scope(session_factory) as session:
        session.add(AgentRow(agent_id=agent_id, current_memory_version="v1"))

    # Matching expected version succeeds.
    with session_scope(session_factory) as session:
        result = session.execute(
            update(AgentRow)
            .where(
                AgentRow.agent_id == agent_id,
                AgentRow.current_memory_version == "v1",
            )
            .values(current_memory_version="v2")
        )
        assert result.rowcount == 1

    # Stale expected version updates 0 rows and preserves v2.
    with session_scope(session_factory) as session:
        stale_result = session.execute(
            update(AgentRow)
            .where(
                AgentRow.agent_id == agent_id,
                AgentRow.current_memory_version == "v1",
            )
            .values(current_memory_version="v3")
        )
        assert stale_result.rowcount == 0

    with session_scope(session_factory) as session:
        assert session.get(AgentRow, agent_id).current_memory_version == "v2"
