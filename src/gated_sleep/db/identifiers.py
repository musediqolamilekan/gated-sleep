"""Explicit deterministic mapping between domain string IDs and PostgreSQL UUIDs.

The domain models in ``gated_sleep.models`` accept arbitrary non-empty strings
(for example ``"agent-001"`` or ``"memory-001"``), while the PostgreSQL schema
uses native ``UUID`` columns.

Rules:
- Valid UUID strings pass through unchanged so UUID-native callers preserve exact values.
- Non-UUID non-empty strings are deterministically mapped with UUIDv5 under a
  fixed Gated Sleep namespace.
- Agent-owned identifiers (memories, evidence, requests, updates, snapshots)
  are scoped by ``agent_uuid`` when hashed so two agents can independently use
  the same human-readable label (e.g. ``"memory-001"``) without colliding on
  global primary keys.
"""

from __future__ import annotations

import uuid

GATED_SLEEP_NAMESPACE = uuid.UUID("7f3d5a1c-8e4b-5d2a-9c6f-1b0e4a7d2c91")


def _clean_identifier(value: str, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string, got {type(value).__name__}.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty.")
    return cleaned


def _parse_uuid_or_none(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def resolve_agent_id(agent_id: str | uuid.UUID) -> uuid.UUID:
    """Resolve a domain agent identifier (string or UUID) to a PostgreSQL UUID."""
    if isinstance(agent_id, uuid.UUID):
        return agent_id
    cleaned = _clean_identifier(agent_id, field_name="agent_id")
    parsed = _parse_uuid_or_none(cleaned)
    if parsed is not None:
        return parsed
    return uuid.uuid5(GATED_SLEEP_NAMESPACE, f"agent:{cleaned}")


def resolve_scoped_id(
    agent_uuid: uuid.UUID,
    kind: str,
    identifier: str | uuid.UUID,
) -> uuid.UUID:
    """Resolve an agent-scoped domain identifier to a PostgreSQL UUID.

    Valid UUID inputs pass through unchanged. Non-UUID strings are hashed with
    UUIDv5 using ``(agent_uuid, kind, identifier)`` to prevent cross-agent
    collisions while remaining deterministic for repeated calls by the same agent.
    """
    if isinstance(identifier, uuid.UUID):
        return identifier
    cleaned_kind = _clean_identifier(kind, field_name="kind")
    cleaned = _clean_identifier(identifier, field_name=f"{cleaned_kind}_id")
    parsed = _parse_uuid_or_none(cleaned)
    if parsed is not None:
        return parsed
    return uuid.uuid5(
        GATED_SLEEP_NAMESPACE,
        f"agent:{agent_uuid}:{cleaned_kind}:{cleaned}",
    )


def resolve_optional_scoped_id(
    agent_uuid: uuid.UUID,
    kind: str,
    identifier: str | uuid.UUID | None,
) -> uuid.UUID | None:
    """Resolve an optional agent-scoped identifier, preserving ``None``."""
    if identifier is None:
        return None
    return resolve_scoped_id(agent_uuid, kind, identifier)


def resolve_update_id(
    agent_uuid: uuid.UUID,
    request_uuid: uuid.UUID,
    update_id: str | uuid.UUID,
) -> uuid.UUID:
    """Resolve a request-scoped update operation ID to a PostgreSQL UUID.

    Valid UUID inputs pass through unchanged. Non-UUID strings are hashed with
    UUIDv5 using ``(agent_uuid, request_uuid, update_id)`` so distinct requests
    for the same agent can reuse request-local labels (e.g. ``"upd-001"``)
    without colliding on ``pk_update_operations``, while retries for the same
    request remain deterministic and agents remain isolated.
    """
    if isinstance(update_id, uuid.UUID):
        return update_id
    cleaned = _clean_identifier(update_id, field_name="update_id")
    parsed = _parse_uuid_or_none(cleaned)
    if parsed is not None:
        return parsed
    return uuid.uuid5(
        GATED_SLEEP_NAMESPACE,
        f"agent:{agent_uuid}:request:{request_uuid}:update:{cleaned}",
    )
