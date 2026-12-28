"""SQLAlchemy 2.x persistence models for Gated Sleep.

These models represent database storage only. Domain validation and memory
lifecycle rules remain in ``gated_sleep.models``, ``gated_sleep.state``, and
``gated_sleep.update_engine``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from gated_sleep.db.base import Base


class AgentRow(Base):
    """Registered agent and its current optimistic-concurrency memory version."""

    __tablename__ = "agents"
    __table_args__ = (
        CheckConstraint(
            "btrim(current_memory_version) <> ''",
            name="current_memory_version_not_blank",
        ),
    )

    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    current_memory_version: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    snapshots: Mapped[list[MemorySnapshotRow]] = relationship(
        back_populates="agent",
    )
    revisions: Mapped[list[MemoryRevisionRow]] = relationship(
        back_populates="agent",
    )
    evidence_items: Mapped[list[EvidenceRow]] = relationship(
        back_populates="agent",
    )
    update_requests: Mapped[list[UpdateRequestRow]] = relationship(
        back_populates="agent",
    )
    audit_events: Mapped[list[AuditEventRow]] = relationship(
        back_populates="agent",
    )


class MemorySnapshotRow(Base):
    """Immutable snapshot metadata linking an agent to a memory version."""

    __tablename__ = "memory_snapshots"
    __table_args__ = (
        UniqueConstraint("agent_id", "version", name="uq_memory_snapshots_agent_id_version"),
        UniqueConstraint("agent_id", "snapshot_id", name="uq_memory_snapshots_agent_id_snapshot_id"),
        CheckConstraint("btrim(version) <> ''", name="version_not_blank"),
        CheckConstraint(
            "parent_version IS NULL OR btrim(parent_version) <> ''",
            name="parent_version_not_blank",
        ),
        CheckConstraint(
            "parent_version IS NULL OR parent_version <> version",
            name="parent_version_differs",
        ),
        Index("ix_memory_snapshots_agent_id_created_at", "agent_id", "created_at"),
    )

    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.agent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    version: Mapped[str] = mapped_column(Text, nullable=False)
    parent_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    agent: Mapped[AgentRow] = relationship(back_populates="snapshots")
    memberships: Mapped[list[SnapshotMemoryRow]] = relationship(
        back_populates="snapshot",
    )


class MemoryRevisionRow(Base):
    """Append-only revision record preserving historical memory states."""

    __tablename__ = "memory_revisions"
    __table_args__ = (
        UniqueConstraint(
            "revision_id",
            "memory_id",
            name="uq_memory_revisions_revision_id_memory_id",
        ),
        UniqueConstraint(
            "agent_id",
            "revision_id",
            name="uq_memory_revisions_agent_id_revision_id",
        ),
        CheckConstraint("btrim(subject) <> ''", name="subject_not_blank"),
        CheckConstraint("btrim(predicate) <> ''", name="predicate_not_blank"),
        CheckConstraint("btrim(value) <> ''", name="value_not_blank"),
        CheckConstraint("btrim(scope) <> ''", name="scope_not_blank"),
        CheckConstraint(
            "status IN ('active', 'superseded', 'archived')",
            name="status_valid",
        ),
        CheckConstraint(
            "valid_until IS NULL OR valid_from IS NULL OR valid_until > valid_from",
            name="validity_period_valid",
        ),
        CheckConstraint(
            "supersedes_memory_id IS NULL OR supersedes_memory_id <> memory_id",
            name="supersedes_differs",
        ),
        Index(
            "ix_memory_revisions_agent_id_memory_id_created_at",
            "agent_id",
            "memory_id",
            "created_at",
        ),
        Index("ix_memory_revisions_agent_id_status", "agent_id", "status"),
    )

    revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.agent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    predicate: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    valid_from: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    valid_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    supersedes_memory_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    agent: Mapped[AgentRow] = relationship(back_populates="revisions")
    snapshot_memberships: Mapped[list[SnapshotMemoryRow]] = relationship(
        back_populates="revision",
    )


class SnapshotMemoryRow(Base):
    """Join table assigning exactly one revision per memory ID in a snapshot."""

    __tablename__ = "snapshot_memories"
    __table_args__ = (
        ForeignKeyConstraint(
            ["revision_id", "memory_id"],
            ["memory_revisions.revision_id", "memory_revisions.memory_id"],
            ondelete="RESTRICT",
            name="fk_snapshot_memories_revision_id_memory_id_memory_revisions",
        ),
        Index(
            "ix_snapshot_memories_revision_id_memory_id",
            "revision_id",
            "memory_id",
        ),
    )

    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memory_snapshots.snapshot_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
    )
    revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )

    snapshot: Mapped[MemorySnapshotRow] = relationship(back_populates="memberships")
    revision: Mapped[MemoryRevisionRow] = relationship(
        back_populates="snapshot_memberships",
        foreign_keys=[revision_id, memory_id],
    )


class EvidenceRow(Base):
    """Agent-scoped evidence records referenced by memory updates."""

    __tablename__ = "evidence"
    __table_args__ = (
        CheckConstraint(
            "evidence_type IN ('conversation', 'document', 'tool_output', 'external_source')",
            name="evidence_type_valid",
        ),
        CheckConstraint("btrim(content) <> ''", name="content_not_blank"),
        Index("ix_evidence_agent_id_observed_at", "agent_id", "observed_at"),
    )

    evidence_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.agent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    evidence_type: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source_reference: Mapped[str | None] = mapped_column(Text, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    agent: Mapped[AgentRow] = relationship(back_populates="evidence_items")


class UpdateRequestRow(Base):
    """Idempotent update request tracking optimistic version expectations."""

    __tablename__ = "update_requests"
    __table_args__ = (
        UniqueConstraint(
            "agent_id",
            "idempotency_key",
            name="uq_update_requests_agent_id_idempotency_key",
        ),
        UniqueConstraint(
            "agent_id",
            "request_id",
            name="uq_update_requests_agent_id_request_id",
        ),
        CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name="idempotency_key_not_blank",
        ),
        CheckConstraint(
            "btrim(expected_memory_version) <> ''",
            name="expected_memory_version_not_blank",
        ),
        CheckConstraint(
            "resulting_memory_version IS NULL OR btrim(resulting_memory_version) <> ''",
            name="resulting_memory_version_not_blank",
        ),
        CheckConstraint(
            "decision IS NULL OR decision IN ('commit', 'reject', 'quarantine')",
            name="decision_valid",
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed')",
            name="status_valid",
        ),
        CheckConstraint(
            "completed_at IS NULL OR completed_at >= created_at",
            name="completed_at_valid",
        ),
        Index(
            "ix_update_requests_agent_id_status_created_at",
            "agent_id",
            "status",
            "created_at",
        ),
    )

    request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.agent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    expected_memory_version: Mapped[str] = mapped_column(Text, nullable=False)
    resulting_memory_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    agent: Mapped[AgentRow] = relationship(back_populates="update_requests")
    operations: Mapped[list[UpdateOperationRow]] = relationship(
        back_populates="request",
    )
    audit_events: Mapped[list[AuditEventRow]] = relationship(
        back_populates="request",
        foreign_keys="AuditEventRow.request_id",
        overlaps="agent",
    )


class UpdateOperationRow(Base):
    """Individual memory mutation operation belonging to an update request."""

    __tablename__ = "update_operations"
    __table_args__ = (
        CheckConstraint(
            "operation IN ('create', 'replace', 'supersede', 'archive')",
            name="operation_valid",
        ),
        CheckConstraint(
            "("
            "  (operation = 'create' AND target_memory_id IS NULL AND new_memory_id IS NOT NULL) OR "
            "  (operation = 'replace' AND target_memory_id IS NOT NULL AND new_memory_id IS NULL) OR "
            "  (operation = 'supersede' AND target_memory_id IS NOT NULL AND new_memory_id IS NOT NULL) OR "
            "  (operation = 'archive' AND target_memory_id IS NOT NULL AND new_memory_id IS NULL)"
            ")",
            name="operation_memory_ids_valid",
        ),
        Index("ix_update_operations_request_id", "request_id"),
        Index(
            "ix_update_operations_target_memory_id",
            "target_memory_id",
            postgresql_where=text("target_memory_id IS NOT NULL"),
        ),
        Index(
            "ix_update_operations_new_memory_id",
            "new_memory_id",
            postgresql_where=text("new_memory_id IS NOT NULL"),
        ),
    )

    update_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("update_requests.request_id", ondelete="RESTRICT"),
        nullable=False,
    )
    operation: Mapped[str] = mapped_column(Text, nullable=False)
    target_memory_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    new_memory_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    request: Mapped[UpdateRequestRow] = relationship(back_populates="operations")


class AuditEventRow(Base):
    """Append-only audit trail scoped to an agent and optional update request."""

    __tablename__ = "audit_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agent_id", "request_id"],
            ["update_requests.agent_id", "update_requests.request_id"],
            ondelete="RESTRICT",
            name="fk_audit_events_agent_id_request_id_update_requests",
        ),
        CheckConstraint("btrim(event_type) <> ''", name="event_type_not_blank"),
        Index("ix_audit_events_agent_id_created_at", "agent_id", "created_at"),
        Index(
            "ix_audit_events_request_id",
            "request_id",
            postgresql_where=text("request_id IS NOT NULL"),
        ),
        Index("ix_audit_events_event_type", "event_type"),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.agent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    request_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    agent: Mapped[AgentRow] = relationship(back_populates="audit_events")
    request: Mapped[UpdateRequestRow | None] = relationship(
        back_populates="audit_events",
        foreign_keys=[agent_id, request_id],
        overlaps="agent,audit_events",
    )
