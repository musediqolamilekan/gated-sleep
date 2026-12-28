"""Transactional PostgreSQL repository for Gated Sleep.

Connects the existing Pydantic domain models (``gated_sleep.models``),
immutable snapshots (``gated_sleep.state``), and in-memory update engine
(``gated_sleep.update_engine``) to PostgreSQL using SQLAlchemy 2.x.

Design notes:
- Uses synchronous SQLAlchemy sessions inside atomic transactions.
- Locks the owning ``agents`` row with ``SELECT ... FOR UPDATE`` and verifies
  ``current_memory_version`` again via compare-and-swap ``UPDATE`` before commit.
- Enforces per-agent idempotency on ``(agent_id, idempotency_key)``.
- Preserves historical memory revisions: mutations always insert new
  ``memory_revisions`` rows and never overwrite prior revisions.
- Reuses untouched revision rows across snapshots via ``snapshot_memories``.
- Maps non-UUID domain string IDs deterministically to UUIDv5 values via
  ``gated_sleep.db.identifiers``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from gated_sleep.db.database import session_scope
from gated_sleep.db.exceptions import (
    AgentAlreadyExistsError,
    AgentNotFoundError,
    DuplicateRequestError,
    PersistenceConflictError,
    SnapshotAlreadyExistsError,
    SnapshotNotFoundError,
    StaleVersionError,
)
from gated_sleep.db.identifiers import (
    resolve_agent_id,
    resolve_optional_scoped_id,
    resolve_scoped_id,
    resolve_update_id,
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
from gated_sleep.models import (
    AdmissionDecision,
    EvidenceRecord,
    MemoryRecord,
    MemoryStatus,
    MemoryUpdate,
    UpdateOperation,
    VerificationRequest,
)
from gated_sleep.state import MemorySnapshot
from gated_sleep.update_engine import apply_updates


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _require_non_blank(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string.")
    return value.strip()


@dataclass(frozen=True, slots=True)
class AgentState:
    """Immutable view of a persisted agent row."""

    agent_id: uuid.UUID
    current_memory_version: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RevisionHistoryEntry:
    """Immutable view of one persisted historical memory revision."""

    revision_id: uuid.UUID
    agent_id: uuid.UUID
    memory_id: uuid.UUID
    record: MemoryRecord


@dataclass(frozen=True, slots=True)
class PersistedSnapshot:
    """Snapshot metadata paired with its reconstructed immutable ``MemorySnapshot``."""

    snapshot_id: uuid.UUID
    agent_id: uuid.UUID
    version: str
    parent_version: str | None
    created_at: datetime
    snapshot: MemorySnapshot


@dataclass(frozen=True, slots=True)
class PersistedUpdateRequest:
    """Immutable view of a persisted update request row."""

    request_id: uuid.UUID
    agent_id: uuid.UUID
    idempotency_key: str
    expected_memory_version: str
    resulting_memory_version: str | None
    decision: str | None
    status: str
    created_at: datetime
    completed_at: datetime | None


@dataclass(frozen=True, slots=True)
class PersistedAuditEvent:
    """Immutable view of a persisted audit event row."""

    event_id: uuid.UUID
    agent_id: uuid.UUID
    request_id: uuid.UUID | None
    event_type: str
    details: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PersistedUpdateResult:
    """Summary returned after an atomic update request commits."""

    request_id: uuid.UUID
    agent_id: uuid.UUID
    idempotency_key: str
    expected_memory_version: str
    resulting_memory_version: str
    snapshot_id: uuid.UUID
    decision: AdmissionDecision
    status: str
    created_revision_ids: tuple[uuid.UUID, ...]
    audit_event_id: uuid.UUID


def _to_agent_state(row: AgentRow) -> AgentState:
    return AgentState(
        agent_id=row.agent_id,
        current_memory_version=row.current_memory_version,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_memory_record(row: MemoryRevisionRow) -> MemoryRecord:
    return MemoryRecord(
        memory_id=str(row.memory_id),
        subject=row.subject,
        predicate=row.predicate,
        value=row.value,
        scope=row.scope,
        status=MemoryStatus(row.status),
        valid_from=row.valid_from,
        valid_until=row.valid_until,
        supersedes_memory_id=(
            str(row.supersedes_memory_id)
            if row.supersedes_memory_id is not None
            else None
        ),
        # NOTE: The initial schema does not store a revision->evidence join table.
        # Evidence linkage is recorded in audit_events.details during commit.
        evidence_ids=(),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_update_request(row: UpdateRequestRow) -> PersistedUpdateRequest:
    return PersistedUpdateRequest(
        request_id=row.request_id,
        agent_id=row.agent_id,
        idempotency_key=row.idempotency_key,
        expected_memory_version=row.expected_memory_version,
        resulting_memory_version=row.resulting_memory_version,
        decision=row.decision,
        status=row.status,
        created_at=row.created_at,
        completed_at=row.completed_at,
    )


def _to_audit_event(row: AuditEventRow) -> PersistedAuditEvent:
    return PersistedAuditEvent(
        event_id=row.event_id,
        agent_id=row.agent_id,
        request_id=row.request_id,
        event_type=row.event_type,
        details=dict(row.details),
        created_at=row.created_at,
    )


def _normalize_update(
    agent_uuid: uuid.UUID,
    update_item: MemoryUpdate,
    *,
    request_uuid: uuid.UUID,
) -> tuple[MemoryUpdate, uuid.UUID, uuid.UUID | None, uuid.UUID | None]:
    update_uuid = resolve_update_id(agent_uuid, request_uuid, update_item.update_id)
    target_uuid = resolve_optional_scoped_id(
        agent_uuid,
        "memory",
        update_item.target_memory_id,
    )
    new_uuid = resolve_optional_scoped_id(
        agent_uuid,
        "memory",
        update_item.new_memory_id,
    )
    evidence_uuids = [
        str(resolve_scoped_id(agent_uuid, "evidence", ev_id))
        for ev_id in update_item.evidence_ids
    ]

    normalized = MemoryUpdate(
        update_id=str(update_uuid),
        operation=update_item.operation,
        target_memory_id=str(target_uuid) if target_uuid is not None else None,
        new_memory_id=str(new_uuid) if new_uuid is not None else None,
        proposed_memory=update_item.proposed_memory,
        evidence_ids=evidence_uuids,
        rationale=update_item.rationale,
    )
    return normalized, update_uuid, target_uuid, new_uuid


def _load_snapshot_with_revisions(
    session: Session,
    agent_uuid: uuid.UUID,
    version: str,
) -> tuple[MemorySnapshotRow, dict[uuid.UUID, MemoryRevisionRow]]:
    snapshot_row = session.scalar(
        select(MemorySnapshotRow).where(
            MemorySnapshotRow.agent_id == agent_uuid,
            MemorySnapshotRow.version == version,
        )
    )
    if snapshot_row is None:
        raise SnapshotNotFoundError(
            f"Snapshot version {version!r} not found for agent {agent_uuid}."
        )

    rows = session.execute(
        select(SnapshotMemoryRow.memory_id, MemoryRevisionRow)
        .join(
            MemoryRevisionRow,
            (SnapshotMemoryRow.revision_id == MemoryRevisionRow.revision_id)
            & (SnapshotMemoryRow.memory_id == MemoryRevisionRow.memory_id),
        )
        .where(
            SnapshotMemoryRow.snapshot_id == snapshot_row.snapshot_id,
            MemoryRevisionRow.agent_id == agent_uuid,
        )
        .order_by(MemoryRevisionRow.created_at.asc(), MemoryRevisionRow.memory_id.asc())
    ).all()

    revisions_by_memory_id = {memory_id: rev_row for memory_id, rev_row in rows}
    return snapshot_row, revisions_by_memory_id


def _build_revision_row(
    *,
    agent_uuid: uuid.UUID,
    memory_uuid: uuid.UUID,
    record: MemoryRecord,
    revision_id: uuid.UUID | None = None,
) -> MemoryRevisionRow:
    supersedes_uuid = resolve_optional_scoped_id(
        agent_uuid,
        "memory",
        record.supersedes_memory_id,
    )
    return MemoryRevisionRow(
        revision_id=revision_id or uuid.uuid4(),
        agent_id=agent_uuid,
        memory_id=memory_uuid,
        subject=record.subject,
        predicate=record.predicate,
        value=record.value,
        scope=record.scope,
        status=record.status.value,
        valid_from=record.valid_from,
        valid_until=record.valid_until,
        supersedes_memory_id=supersedes_uuid,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _persist_evidence_in_session(
    session: Session,
    agent_uuid: uuid.UUID,
    evidence: Sequence[EvidenceRecord],
    now: datetime,
) -> list[str]:
    supplied_evidence_uuids: list[str] = []
    for ev_item in evidence:
        ev_uuid = resolve_scoped_id(agent_uuid, "evidence", ev_item.evidence_id)
        supplied_evidence_uuids.append(str(ev_uuid))
        existing_ev = session.get(EvidenceRow, ev_uuid)
        if existing_ev is not None:
            if existing_ev.agent_id != agent_uuid:
                raise PersistenceConflictError(
                    f"Evidence ID {ev_uuid} belongs to another agent."
                )
            continue
        session.add(
            EvidenceRow(
                evidence_id=ev_uuid,
                agent_id=agent_uuid,
                evidence_type=ev_item.evidence_type.value,
                content=ev_item.content,
                source_reference=ev_item.source_reference,
                observed_at=ev_item.observed_at,
                created_at=now,
            )
        )
    if evidence:
        session.flush()
    return supplied_evidence_uuids


def _persist_request_and_operations_in_session(
    session: Session,
    *,
    request_uuid: uuid.UUID,
    agent_uuid: uuid.UUID,
    idempotency_key: str,
    expected_memory_version: str,
    resulting_memory_version: str | None,
    decision: AdmissionDecision,
    status: str,
    normalized_pairs: list[tuple[MemoryUpdate, uuid.UUID, uuid.UUID | None, uuid.UUID | None]],
    now: datetime,
) -> UpdateRequestRow:
    request_row = UpdateRequestRow(
        request_id=request_uuid,
        agent_id=agent_uuid,
        idempotency_key=idempotency_key,
        expected_memory_version=expected_memory_version,
        resulting_memory_version=resulting_memory_version,
        decision=decision.value,
        status=status,
        created_at=now,
        completed_at=now,
    )
    session.add(request_row)
    session.flush()

    operation_rows = [
        UpdateOperationRow(
            update_id=update_uuid,
            request_id=request_uuid,
            operation=norm_upd.operation.value,
            target_memory_id=target_uuid,
            new_memory_id=new_uuid,
            rationale=norm_upd.rationale,
            created_at=now,
        )
        for norm_upd, update_uuid, target_uuid, new_uuid in normalized_pairs
    ]
    session.add_all(operation_rows)
    return request_row


def _serialize_operations_for_audit(
    normalized_pairs: list[tuple[MemoryUpdate, uuid.UUID, uuid.UUID | None, uuid.UUID | None]],
) -> list[dict[str, Any]]:
    return [
        {
            "update_id": str(update_uuid),
            "operation": norm_upd.operation.value,
            "target_memory_id": str(target_uuid) if target_uuid is not None else None,
            "new_memory_id": str(new_uuid) if new_uuid is not None else None,
            "evidence_ids": list(norm_upd.evidence_ids),
        }
        for norm_upd, update_uuid, target_uuid, new_uuid in normalized_pairs
    ]


class MemoryRepository:
    """Synchronous PostgreSQL repository managing agents, snapshots, and updates."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        """Open a single atomic database transaction managed by this repository."""
        with session_scope(self._session_factory) as session:
            yield session

    def _lock_agent_in_session(
        self,
        session: Session,
        agent_uuid: uuid.UUID,
    ) -> AgentRow:
        agent = session.scalar(
            select(AgentRow)
            .where(AgentRow.agent_id == agent_uuid)
            .with_for_update()
        )
        if agent is None:
            raise AgentNotFoundError(f"Agent not found: {agent_uuid}.")
        return agent

    def _find_request_in_session(
        self,
        session: Session,
        agent_uuid: uuid.UUID,
        idempotency_key: str,
    ) -> UpdateRequestRow | None:
        return session.scalar(
            select(UpdateRequestRow).where(
                UpdateRequestRow.agent_id == agent_uuid,
                UpdateRequestRow.idempotency_key == idempotency_key,
            )
        )

    def _latest_audit_event_in_session(
        self,
        session: Session,
        agent_uuid: uuid.UUID,
        request_uuid: uuid.UUID,
    ) -> AuditEventRow | None:
        return session.scalar(
            select(AuditEventRow)
            .where(
                AuditEventRow.agent_id == agent_uuid,
                AuditEventRow.request_id == request_uuid,
            )
            .order_by(
                AuditEventRow.created_at.desc(),
                AuditEventRow.event_id.desc(),
            )
            .limit(1)
        )

    def _commit_update_in_session(
        self,
        session: Session,
        *,
        agent_uuid: uuid.UUID,
        request_uuid: uuid.UUID,
        idempotency_key: str,
        expected_memory_version: str,
        new_version: str,
        current_rev_rows: dict[uuid.UUID, MemoryRevisionRow],
        current_snapshot: MemorySnapshot,
        normalized_pairs: list[tuple[MemoryUpdate, uuid.UUID, uuid.UUID | None, uuid.UUID | None]],
        evidence: Sequence[EvidenceRecord],
        now: datetime,
        extra_audit_details: dict[str, Any] | None = None,
    ) -> PersistedUpdateResult:
        normalized_updates = tuple(pair[0] for pair in normalized_pairs)

        supplied_evidence_uuids = _persist_evidence_in_session(
            session,
            agent_uuid,
            evidence,
            now,
        )

        referenced_ev_uuids = {
            uuid.UUID(ev_id)
            for upd in normalized_updates
            for ev_id in upd.evidence_ids
        }
        available_evidence_ids: set[str] = set()
        if referenced_ev_uuids:
            persisted_ev_ids = session.scalars(
                select(EvidenceRow.evidence_id).where(
                    EvidenceRow.agent_id == agent_uuid,
                    EvidenceRow.evidence_id.in_(referenced_ev_uuids),
                )
            ).all()
            available_evidence_ids = {str(ev_id) for ev_id in persisted_ev_ids}

        updated_snapshot = apply_updates(
            snapshot=current_snapshot,
            updates=normalized_updates,
            available_evidence_ids=available_evidence_ids,
            new_version=new_version,
            expected_version=expected_memory_version,
        )

        _persist_request_and_operations_in_session(
            session,
            request_uuid=request_uuid,
            agent_uuid=agent_uuid,
            idempotency_key=idempotency_key,
            expected_memory_version=expected_memory_version,
            resulting_memory_version=new_version,
            decision=AdmissionDecision.COMMIT,
            status="completed",
            normalized_pairs=normalized_pairs,
            now=now,
        )

        mutated_memory_ids: set[uuid.UUID] = set()
        for norm_upd, _, target_uuid, new_uuid in normalized_pairs:
            if target_uuid is not None:
                mutated_memory_ids.add(target_uuid)
            if new_uuid is not None and norm_upd.operation in {
                UpdateOperation.CREATE,
                UpdateOperation.SUPERSEDE,
            }:
                mutated_memory_ids.add(new_uuid)

        new_revision_rows: list[MemoryRevisionRow] = []
        snapshot_memberships: list[tuple[uuid.UUID, uuid.UUID]] = []

        for record in updated_snapshot.memories:
            mem_uuid = uuid.UUID(record.memory_id)
            if mem_uuid in mutated_memory_ids or mem_uuid not in current_rev_rows:
                rev_row = _build_revision_row(
                    agent_uuid=agent_uuid,
                    memory_uuid=mem_uuid,
                    record=record,
                )
                new_revision_rows.append(rev_row)
                snapshot_memberships.append((mem_uuid, rev_row.revision_id))
            else:
                existing_rev = current_rev_rows[mem_uuid]
                snapshot_memberships.append((mem_uuid, existing_rev.revision_id))

        session.add_all(new_revision_rows)
        session.flush()

        snapshot_row = MemorySnapshotRow(
            snapshot_id=uuid.uuid4(),
            agent_id=agent_uuid,
            version=new_version,
            parent_version=expected_memory_version,
            created_at=now,
        )
        session.add(snapshot_row)
        session.flush()

        session.add_all(
            [
                SnapshotMemoryRow(
                    snapshot_id=snapshot_row.snapshot_id,
                    memory_id=mem_uuid,
                    revision_id=rev_id,
                )
                for mem_uuid, rev_id in snapshot_memberships
            ]
        )

        cas_result = session.execute(
            update(AgentRow)
            .where(
                AgentRow.agent_id == agent_uuid,
                AgentRow.current_memory_version == expected_memory_version,
            )
            .values(
                current_memory_version=new_version,
                updated_at=now,
            )
        )
        if cas_result.rowcount != 1:
            raise StaleVersionError(
                f"Concurrent update rejected for agent {agent_uuid}: "
                f"expected {expected_memory_version}."
            )

        created_revision_ids = tuple(row.revision_id for row in new_revision_rows)
        details: dict[str, Any] = {
            "idempotency_key": idempotency_key,
            "expected_memory_version": expected_memory_version,
            "resulting_memory_version": new_version,
            "parent_version": expected_memory_version,
            "snapshot_id": str(snapshot_row.snapshot_id),
            "decision": AdmissionDecision.COMMIT.value,
            "operations": _serialize_operations_for_audit(normalized_pairs),
            "created_revision_ids": [str(rev_id) for rev_id in created_revision_ids],
            "supplied_evidence_ids": supplied_evidence_uuids,
        }
        if extra_audit_details:
            details.update(extra_audit_details)

        audit_row = AuditEventRow(
            event_id=uuid.uuid4(),
            agent_id=agent_uuid,
            request_id=request_uuid,
            event_type="update_request.committed",
            details=details,
            created_at=now,
        )
        session.add(audit_row)
        session.flush()

        return PersistedUpdateResult(
            request_id=request_uuid,
            agent_id=agent_uuid,
            idempotency_key=idempotency_key,
            expected_memory_version=expected_memory_version,
            resulting_memory_version=new_version,
            snapshot_id=snapshot_row.snapshot_id,
            decision=AdmissionDecision.COMMIT,
            status="completed",
            created_revision_ids=created_revision_ids,
            audit_event_id=audit_row.event_id,
        )

    def _record_non_commit_in_session(
        self,
        session: Session,
        *,
        agent_uuid: uuid.UUID,
        request_uuid: uuid.UUID,
        idempotency_key: str,
        expected_memory_version: str,
        current_memory_version: str,
        decision: AdmissionDecision,
        normalized_pairs: list[tuple[MemoryUpdate, uuid.UUID, uuid.UUID | None, uuid.UUID | None]],
        audit_details: dict[str, Any],
        now: datetime,
    ) -> AuditEventRow:
        if decision == AdmissionDecision.COMMIT:
            raise ValueError("_record_non_commit_in_session cannot record COMMIT.")

        _persist_request_and_operations_in_session(
            session,
            request_uuid=request_uuid,
            agent_uuid=agent_uuid,
            idempotency_key=idempotency_key,
            expected_memory_version=expected_memory_version,
            resulting_memory_version=None,
            decision=decision,
            status="completed",
            normalized_pairs=normalized_pairs,
            now=now,
        )

        event_type = (
            "update_request.rejected"
            if decision == AdmissionDecision.REJECT
            else "update_request.quarantined"
        )
        details: dict[str, Any] = {
            "idempotency_key": idempotency_key,
            "expected_memory_version": expected_memory_version,
            "current_memory_version": current_memory_version,
            "resulting_memory_version": None,
            "decision": decision.value,
            "operations": _serialize_operations_for_audit(normalized_pairs),
        }
        details.update(audit_details)

        audit_row = AuditEventRow(
            event_id=uuid.uuid4(),
            agent_id=agent_uuid,
            request_id=request_uuid,
            event_type=event_type,
            details=details,
            created_at=now,
        )
        session.add(audit_row)
        session.flush()
        return audit_row

    # ------------------------------------------------------------------
    # Agent management
    # ------------------------------------------------------------------

    def create_agent(
        self,
        agent_id: str | uuid.UUID,
        *,
        initial_version: str = "v0",
    ) -> AgentState:
        """Create a new agent with an initial memory version."""
        agent_uuid = resolve_agent_id(agent_id)
        version = _require_non_blank(initial_version, field_name="initial_version")
        now = _utc_now()

        try:
            with session_scope(self._session_factory) as session:
                row = AgentRow(
                    agent_id=agent_uuid,
                    current_memory_version=version,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                session.flush()
                return _to_agent_state(row)
        except IntegrityError as exc:
            raise AgentAlreadyExistsError(
                f"Agent already exists: {agent_uuid}."
            ) from exc

    def get_agent(self, agent_id: str | uuid.UUID) -> AgentState | None:
        """Retrieve an agent by domain string or UUID, returning ``None`` if missing."""
        agent_uuid = resolve_agent_id(agent_id)
        with session_scope(self._session_factory) as session:
            row = session.get(AgentRow, agent_uuid)
            return _to_agent_state(row) if row is not None else None

    # ------------------------------------------------------------------
    # Snapshot & revision persistence
    # ------------------------------------------------------------------

    def save_revision(
        self,
        agent_id: str | uuid.UUID,
        record: MemoryRecord,
        *,
        revision_id: uuid.UUID | None = None,
    ) -> RevisionHistoryEntry:
        """Append a new immutable memory revision for an agent.

        Never overwrites an existing revision row.
        """
        agent_uuid = resolve_agent_id(agent_id)
        memory_uuid = resolve_scoped_id(agent_uuid, "memory", record.memory_id)

        with session_scope(self._session_factory) as session:
            agent = session.get(AgentRow, agent_uuid)
            if agent is None:
                raise AgentNotFoundError(f"Agent not found: {agent_uuid}.")

            row = _build_revision_row(
                agent_uuid=agent_uuid,
                memory_uuid=memory_uuid,
                record=record,
                revision_id=revision_id,
            )
            session.add(row)
            session.flush()
            return RevisionHistoryEntry(
                revision_id=row.revision_id,
                agent_id=row.agent_id,
                memory_id=row.memory_id,
                record=_to_memory_record(row),
            )

    def get_memory_history(
        self,
        agent_id: str | uuid.UUID,
        memory_id: str | uuid.UUID,
    ) -> tuple[RevisionHistoryEntry, ...]:
        """Return all historical revisions for one agent memory in chronological order."""
        agent_uuid = resolve_agent_id(agent_id)
        memory_uuid = resolve_scoped_id(agent_uuid, "memory", memory_id)

        with session_scope(self._session_factory) as session:
            rows = session.scalars(
                select(MemoryRevisionRow)
                .where(
                    MemoryRevisionRow.agent_id == agent_uuid,
                    MemoryRevisionRow.memory_id == memory_uuid,
                )
                .order_by(
                    MemoryRevisionRow.updated_at.asc(),
                    MemoryRevisionRow.created_at.asc(),
                    MemoryRevisionRow.revision_id.asc(),
                )
            ).all()
            return tuple(
                RevisionHistoryEntry(
                    revision_id=row.revision_id,
                    agent_id=row.agent_id,
                    memory_id=row.memory_id,
                    record=_to_memory_record(row),
                )
                for row in rows
            )

    def save_snapshot(
        self,
        agent_id: str | uuid.UUID,
        version: str,
        memories: Sequence[MemoryRecord],
        *,
        parent_version: str | None = None,
        snapshot_id: str | uuid.UUID | None = None,
        update_agent_version: bool = False,
    ) -> PersistedSnapshot:
        """Persist a snapshot and append-only revision rows for its memories.

        When ``update_agent_version=True``, advances the agent's
        ``current_memory_version`` atomically in the same transaction (and if
        ``parent_version`` is provided, checks it against the locked agent row).
        """
        agent_uuid = resolve_agent_id(agent_id)
        clean_version = _require_non_blank(version, field_name="version")
        clean_parent = (
            _require_non_blank(parent_version, field_name="parent_version")
            if parent_version is not None
            else None
        )
        resolved_snapshot_id = (
            resolve_scoped_id(agent_uuid, "snapshot", snapshot_id)
            if snapshot_id is not None
            else uuid.uuid4()
        )

        # Validate uniqueness of logical memory IDs before hitting the database.
        seen_memory_ids: set[uuid.UUID] = set()
        normalized_records: list[tuple[uuid.UUID, MemoryRecord]] = []
        for record in memories:
            memory_uuid = resolve_scoped_id(agent_uuid, "memory", record.memory_id)
            if memory_uuid in seen_memory_ids:
                raise ValueError(
                    f"Duplicate memory ID in snapshot: {record.memory_id!r}."
                )
            seen_memory_ids.add(memory_uuid)
            normalized_records.append((memory_uuid, record))

        now = _utc_now()
        try:
            with session_scope(self._session_factory) as session:
                agent = session.scalar(
                    select(AgentRow)
                    .where(AgentRow.agent_id == agent_uuid)
                    .with_for_update()
                )
                if agent is None:
                    raise AgentNotFoundError(f"Agent not found: {agent_uuid}.")

                if update_agent_version and clean_parent is not None:
                    if agent.current_memory_version != clean_parent:
                        raise StaleVersionError(
                            f"Stale memory version. Expected {clean_parent}, "
                            f"current is {agent.current_memory_version}."
                        )

                snapshot_row = MemorySnapshotRow(
                    snapshot_id=resolved_snapshot_id,
                    agent_id=agent_uuid,
                    version=clean_version,
                    parent_version=clean_parent,
                    created_at=now,
                )
                session.add(snapshot_row)

                persisted_records: list[MemoryRecord] = []
                revision_rows: list[MemoryRevisionRow] = []
                for memory_uuid, record in normalized_records:
                    rev_row = _build_revision_row(
                        agent_uuid=agent_uuid,
                        memory_uuid=memory_uuid,
                        record=record,
                    )
                    revision_rows.append(rev_row)
                    persisted_records.append(_to_memory_record(rev_row))

                session.add_all(revision_rows)
                session.flush()

                session.add_all(
                    [
                        SnapshotMemoryRow(
                            snapshot_id=snapshot_row.snapshot_id,
                            memory_id=rev_row.memory_id,
                            revision_id=rev_row.revision_id,
                        )
                        for rev_row in revision_rows
                    ]
                )

                if update_agent_version:
                    expected = agent.current_memory_version
                    cas = session.execute(
                        update(AgentRow)
                        .where(
                            AgentRow.agent_id == agent_uuid,
                            AgentRow.current_memory_version == expected,
                        )
                        .values(
                            current_memory_version=clean_version,
                            updated_at=now,
                        )
                    )
                    if cas.rowcount != 1:
                        raise StaleVersionError(
                            f"Concurrent update changed agent {agent_uuid} "
                            f"away from version {expected}."
                        )

                session.flush()
                return PersistedSnapshot(
                    snapshot_id=snapshot_row.snapshot_id,
                    agent_id=snapshot_row.agent_id,
                    version=snapshot_row.version,
                    parent_version=snapshot_row.parent_version,
                    created_at=snapshot_row.created_at,
                    snapshot=MemorySnapshot(
                        version=clean_version,
                        memories=tuple(persisted_records),
                    ),
                )
        except IntegrityError as exc:
            raise SnapshotAlreadyExistsError(
                f"Snapshot {clean_version!r} already exists for agent {agent_uuid}."
            ) from exc

    def get_snapshot(
        self,
        agent_id: str | uuid.UUID,
        version: str | None = None,
    ) -> PersistedSnapshot | None:
        """Retrieve a snapshot and all of its memory revisions.

        Defaults to the agent's ``current_memory_version`` when ``version`` is omitted.
        Returns ``None`` if the agent or snapshot does not exist.
        """
        agent_uuid = resolve_agent_id(agent_id)
        with session_scope(self._session_factory) as session:
            target_version = version
            if target_version is None:
                agent = session.get(AgentRow, agent_uuid)
                if agent is None:
                    return None
                target_version = agent.current_memory_version

            try:
                snapshot_row, rev_map = _load_snapshot_with_revisions(
                    session,
                    agent_uuid,
                    target_version,
                )
            except SnapshotNotFoundError:
                return None

            records = tuple(_to_memory_record(row) for row in rev_map.values())
            return PersistedSnapshot(
                snapshot_id=snapshot_row.snapshot_id,
                agent_id=snapshot_row.agent_id,
                version=snapshot_row.version,
                parent_version=snapshot_row.parent_version,
                created_at=snapshot_row.created_at,
                snapshot=MemorySnapshot(
                    version=snapshot_row.version,
                    memories=records,
                ),
            )

    # ------------------------------------------------------------------
    # Idempotency & audit lookups
    # ------------------------------------------------------------------

    def get_update_request(
        self,
        agent_id: str | uuid.UUID,
        idempotency_key: str,
    ) -> PersistedUpdateRequest | None:
        """Look up a previously recorded update request by agent and idempotency key."""
        agent_uuid = resolve_agent_id(agent_id)
        clean_key = _require_non_blank(idempotency_key, field_name="idempotency_key")
        with session_scope(self._session_factory) as session:
            row = session.scalar(
                select(UpdateRequestRow).where(
                    UpdateRequestRow.agent_id == agent_uuid,
                    UpdateRequestRow.idempotency_key == clean_key,
                )
            )
            return _to_update_request(row) if row is not None else None

    def get_audit_events(
        self,
        agent_id: str | uuid.UUID,
        *,
        request_id: str | uuid.UUID | None = None,
    ) -> tuple[PersistedAuditEvent, ...]:
        """Return audit events for an agent (optionally filtered to one request)."""
        agent_uuid = resolve_agent_id(agent_id)
        request_uuid = resolve_optional_scoped_id(agent_uuid, "request", request_id)
        with session_scope(self._session_factory) as session:
            stmt = select(AuditEventRow).where(AuditEventRow.agent_id == agent_uuid)
            if request_uuid is not None:
                stmt = stmt.where(AuditEventRow.request_id == request_uuid)
            stmt = stmt.order_by(
                AuditEventRow.created_at.asc(),
                AuditEventRow.event_id.asc(),
            )
            rows = session.scalars(stmt).all()
            return tuple(_to_audit_event(row) for row in rows)

    # ------------------------------------------------------------------
    # Atomic update transactions
    # ------------------------------------------------------------------

    def apply_update_request(
        self,
        request: VerificationRequest,
        *,
        new_version: str,
    ) -> PersistedUpdateResult:
        """Atomically validate, apply, and persist a ``VerificationRequest``."""
        return self.apply_batch_updates(
            agent_id=request.agent_id,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            expected_memory_version=request.expected_memory_version,
            new_version=new_version,
            updates=request.updates,
            evidence=request.evidence,
        )

    def apply_batch_updates(
        self,
        agent_id: str | uuid.UUID,
        *,
        request_id: str | uuid.UUID,
        idempotency_key: str,
        expected_memory_version: str,
        new_version: str,
        updates: Sequence[MemoryUpdate],
        evidence: Sequence[EvidenceRecord] = (),
    ) -> PersistedUpdateResult:
        """Atomically apply one batch of updates against an agent's current snapshot.

        Transaction sequence:
        1. Lock the ``agents`` row with ``SELECT ... FOR UPDATE``.
        2. Enforce per-agent idempotency on ``idempotency_key``.
        3. Verify ``agent.current_memory_version == expected_memory_version``.
        4. Load the authoritative snapshot and its memory revisions.
        5. Persist supplied evidence (rejecting cross-agent evidence ID conflicts)
           and gather available agent evidence IDs.
        6. Delegate validation and lifecycle rules to ``gated_sleep.update_engine.apply_updates``.
        7. Insert ``update_requests`` and ``update_operations`` rows.
        8. Insert new append-only ``memory_revisions`` rows for mutated/created memories
           and reuse existing ``revision_id``s for untouched memories.
        9. Insert the new ``memory_snapshots`` row and ``snapshot_memories`` memberships.
        10. Advance ``agents.current_memory_version`` via compare-and-swap ``UPDATE``.
        11. Record an ``audit_events`` entry capturing the full trace.
        """
        agent_uuid = resolve_agent_id(agent_id)
        request_uuid = resolve_scoped_id(agent_uuid, "request", request_id)
        clean_key = _require_non_blank(idempotency_key, field_name="idempotency_key")
        clean_expected = _require_non_blank(
            expected_memory_version,
            field_name="expected_memory_version",
        )
        clean_new = _require_non_blank(new_version, field_name="new_version")

        normalized_pairs = [
            _normalize_update(agent_uuid, item, request_uuid=request_uuid)
            for item in updates
        ]

        now = _utc_now()
        with self.transaction() as session:
            # 1. Serialize concurrent updates for the same agent.
            agent = self._lock_agent_in_session(session, agent_uuid)

            # 2. Enforce per-agent idempotency before applying any mutations.
            existing_request = self._find_request_in_session(
                session,
                agent_uuid,
                clean_key,
            )
            if existing_request is not None:
                raise DuplicateRequestError(
                    f"Duplicate idempotency key {clean_key!r} for agent {agent_uuid}.",
                    existing_request_id=existing_request.request_id,
                    existing_status=existing_request.status,
                    existing_decision=existing_request.decision,
                    existing_resulting_version=existing_request.resulting_memory_version,
                )

            # 3. Optimistic concurrency check against locked current version.
            if agent.current_memory_version != clean_expected:
                raise StaleVersionError(
                    f"Stale memory version. Expected {clean_expected}, "
                    f"but current version is {agent.current_memory_version}."
                )

            # 4. Load authoritative snapshot from PostgreSQL.
            _, current_rev_rows = _load_snapshot_with_revisions(
                session,
                agent_uuid,
                clean_expected,
            )
            current_records = tuple(
                _to_memory_record(row) for row in current_rev_rows.values()
            )
            current_snapshot = MemorySnapshot(
                version=clean_expected,
                memories=current_records,
            )

            # 5-11. Delegate atomic commit sequence to shared session helper.
            return self._commit_update_in_session(
                session,
                agent_uuid=agent_uuid,
                request_uuid=request_uuid,
                idempotency_key=clean_key,
                expected_memory_version=clean_expected,
                new_version=clean_new,
                current_rev_rows=current_rev_rows,
                current_snapshot=current_snapshot,
                normalized_pairs=normalized_pairs,
                evidence=evidence,
                now=now,
            )
