"""PostgreSQL persistence foundation for gated_sleep.

This package is intentionally decoupled from the domain models and
in-memory update engine in ``gated_sleep.models``, ``gated_sleep.state``,
and ``gated_sleep.update_engine``.
"""

from gated_sleep.db.base import Base
from gated_sleep.db.config import DatabaseSettings, load_database_settings
from gated_sleep.db.database import (
    create_db_engine,
    create_session_factory,
    get_engine,
    get_session_factory,
    session_scope,
)
from gated_sleep.db.exceptions import (
    AgentAlreadyExistsError,
    AgentNotFoundError,
    DuplicateRequestError,
    PersistenceConflictError,
    PersistenceError,
    SnapshotAlreadyExistsError,
    SnapshotNotFoundError,
    StaleVersionError,
)
from gated_sleep.db.identifiers import (
    GATED_SLEEP_NAMESPACE,
    resolve_agent_id,
    resolve_optional_scoped_id,
    resolve_scoped_id,
    resolve_update_id,
)
from gated_sleep.db.repository import (
    AgentState,
    MemoryRepository,
    PersistedAuditEvent,
    PersistedSnapshot,
    PersistedUpdateRequest,
    PersistedUpdateResult,
    RevisionHistoryEntry,
)

__all__ = [
    "AgentAlreadyExistsError",
    "AgentNotFoundError",
    "AgentState",
    "Base",
    "DatabaseSettings",
    "DuplicateRequestError",
    "GATED_SLEEP_NAMESPACE",
    "MemoryRepository",
    "PersistedAuditEvent",
    "PersistedSnapshot",
    "PersistedUpdateRequest",
    "PersistedUpdateResult",
    "PersistenceConflictError",
    "PersistenceError",
    "RevisionHistoryEntry",
    "SnapshotAlreadyExistsError",
    "SnapshotNotFoundError",
    "StaleVersionError",
    "create_db_engine",
    "create_session_factory",
    "get_engine",
    "get_session_factory",
    "load_database_settings",
    "resolve_agent_id",
    "resolve_optional_scoped_id",
    "resolve_scoped_id",
    "resolve_update_id",
    "session_scope",
]
