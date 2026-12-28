"""Domain-neutral exceptions raised by the persistence and transaction layer."""

from __future__ import annotations

import uuid


class PersistenceError(Exception):
    """Base class for all Gated Sleep persistence errors."""


class AgentNotFoundError(PersistenceError):
    """Raised when an operation references an agent that does not exist."""


class AgentAlreadyExistsError(PersistenceError):
    """Raised when attempting to create an agent ID that already exists."""


class SnapshotNotFoundError(PersistenceError):
    """Raised when a requested snapshot version does not exist."""


class SnapshotAlreadyExistsError(PersistenceError):
    """Raised when attempting to persist a duplicate snapshot version."""


class StaleVersionError(PersistenceError):
    """Raised when the expected memory version does not match persisted state."""


class PersistenceConflictError(PersistenceError):
    """Raised on cross-agent or ownership integrity conflicts."""


class DuplicateRequestError(PersistenceError):
    """Raised when an agent submits a request with an already-used idempotency key."""

    def __init__(
        self,
        message: str,
        *,
        existing_request_id: uuid.UUID,
        existing_status: str,
        existing_decision: str | None,
        existing_resulting_version: str | None,
    ) -> None:
        super().__init__(message)
        self.existing_request_id = existing_request_id
        self.existing_status = existing_status
        self.existing_decision = existing_decision
        self.existing_resulting_version = existing_resulting_version
