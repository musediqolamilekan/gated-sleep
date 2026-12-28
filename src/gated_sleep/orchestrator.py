"""Verification orchestration service connecting verification to PostgreSQL.

Coordinates idempotency, optimistic concurrency (``SELECT ... FOR UPDATE`` +
compare-and-swap), verification execution, atomic persistence of ``COMMIT`` /
``REJECT`` / ``QUARANTINE`` outcomes, and audit logging inside one transaction.

This module has no FastAPI, Supabase SDK, or external agent framework
dependencies. Logs contain identifiers, versions, and decisions only — never
database credentials or raw evidence content.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from gated_sleep.db.identifiers import (
    resolve_agent_id,
    resolve_optional_scoped_id,
    resolve_scoped_id,
)
from gated_sleep.db.models import AuditEventRow, UpdateRequestRow
from gated_sleep.db.repository import (
    MemoryRepository,
    _load_snapshot_with_revisions,
    _normalize_update,
    _to_memory_record,
)
from gated_sleep.models import (
    AdmissionDecision,
    CheckResult,
    ContextCompleteness,
    ContextManifest,
    EvidenceRecord,
    MemoryRecord,
    VerificationRequest,
    VerificationResult,
)
from gated_sleep.state import MemorySnapshot
from gated_sleep.verification import DefaultMemoryVerifier, Verifier

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _require_non_blank(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string.")
    return value.strip()


@dataclass(frozen=True, slots=True)
class OrchestrationResult:
    """Durable outcome returned after processing a ``VerificationRequest``."""

    verification: VerificationResult
    request_id: uuid.UUID
    agent_id: uuid.UUID
    idempotency_key: str
    status: str
    resulting_memory_version: str | None
    snapshot_id: uuid.UUID | None
    created_revision_ids: tuple[uuid.UUID, ...]
    audit_event_id: uuid.UUID | None
    replayed: bool = False


def _normalize_request(
    request: VerificationRequest,
    agent_uuid: uuid.UUID,
    request_uuid: uuid.UUID,
) -> tuple[
    VerificationRequest,
    list[tuple[Any, uuid.UUID, uuid.UUID | None, uuid.UUID | None]],
]:
    normalized_pairs = [
        _normalize_update(agent_uuid, item, request_uuid=request_uuid)
        for item in request.updates
    ]
    normalized_updates = tuple(pair[0] for pair in normalized_pairs)

    normalized_evidence = tuple(
        EvidenceRecord(
            evidence_id=str(resolve_scoped_id(agent_uuid, "evidence", ev.evidence_id)),
            evidence_type=ev.evidence_type,
            content=ev.content,
            source_reference=ev.source_reference,
            observed_at=ev.observed_at,
        )
        for ev in request.evidence
    )

    normalized_memories = tuple(
        MemoryRecord(
            memory_id=str(resolve_scoped_id(agent_uuid, "memory", mem.memory_id)),
            subject=mem.subject,
            predicate=mem.predicate,
            value=mem.value,
            scope=mem.scope,
            status=mem.status,
            evidence_ids=tuple(
                str(resolve_scoped_id(agent_uuid, "evidence", ev_id))
                for ev_id in mem.evidence_ids
            ),
            created_at=mem.created_at,
            updated_at=mem.updated_at,
            valid_from=mem.valid_from,
            valid_until=mem.valid_until,
            supersedes_memory_id=(
                str(resolve_optional_scoped_id(agent_uuid, "memory", mem.supersedes_memory_id))
                if mem.supersedes_memory_id is not None
                else None
            ),
        )
        for mem in request.current_memories
    )

    normalized_manifest = ContextManifest(
        snapshot_id=str(
            resolve_scoped_id(agent_uuid, "snapshot", request.context_manifest.snapshot_id)
        ),
        memory_version=request.context_manifest.memory_version,
        scope_description=request.context_manifest.scope_description,
        included_memory_ids=tuple(
            str(resolve_scoped_id(agent_uuid, "memory", mem_id))
            for mem_id in request.context_manifest.included_memory_ids
        ),
        completeness=request.context_manifest.completeness,
        omitted_memory_count=request.context_manifest.omitted_memory_count,
    )

    normalized_request = VerificationRequest(
        request_id=str(request_uuid),
        idempotency_key=request.idempotency_key,
        agent_id=str(agent_uuid),
        expected_memory_version=request.expected_memory_version,
        context_manifest=normalized_manifest,
        current_memories=normalized_memories,
        evidence=normalized_evidence,
        updates=normalized_updates,
    )
    return normalized_request, normalized_pairs


def _serialize_verification_for_audit(
    verification: VerificationResult,
    request: VerificationRequest,
) -> dict[str, Any]:
    return {
        "verified_memory_version": verification.verified_memory_version,
        "checked_at": verification.checked_at.isoformat(),
        "checks": [
            {
                "check_name": check.check_name,
                "passed": check.passed,
                "explanation": check.explanation,
            }
            for check in verification.checks
        ],
        "reasons": list(verification.reasons),
        "context_completeness": request.context_manifest.completeness.value,
        "omitted_memory_count": request.context_manifest.omitted_memory_count,
    }


def _enforce_incomplete_context_guard(
    verification: VerificationResult,
    request: VerificationRequest,
) -> VerificationResult:
    """Guarantee incomplete/unknown context can never auto-COMMIT."""
    completeness = request.context_manifest.completeness
    omitted_count = request.context_manifest.omitted_memory_count
    if verification.decision != AdmissionDecision.COMMIT:
        return verification
    if completeness == ContextCompleteness.COMPLETE and omitted_count == 0:
        return verification

    reason = (
        f"Incomplete context prevents automatic commit "
        f"(completeness={completeness.value}, omitted_memory_count={omitted_count})."
    )
    guard_check = CheckResult(
        check_name="context_completeness_guard",
        passed=False,
        explanation=reason,
    )
    return VerificationResult(
        request_id=verification.request_id,
        decision=AdmissionDecision.QUARANTINE,
        checks=verification.checks + (guard_check,),
        reasons=verification.reasons + (reason,),
        checked_at=verification.checked_at,
        verified_memory_version=verification.verified_memory_version,
    )


def _build_stale_version_result(
    request_uuid: uuid.UUID,
    expected_version: str,
    current_version: str,
    checked_at: datetime,
) -> VerificationResult:
    reason = (
        f"Stale memory version: expected {expected_version!r}, "
        f"but current version is {current_version!r}."
    )
    return VerificationResult(
        request_id=str(request_uuid),
        decision=AdmissionDecision.REJECT,
        checks=(
            CheckResult(
                check_name="version_match",
                passed=False,
                explanation=reason,
            ),
        ),
        reasons=(reason,),
        checked_at=checked_at,
        verified_memory_version=current_version,
    )


def _reconstruct_replay_result(
    existing_request: UpdateRequestRow,
    latest_audit: AuditEventRow | None,
) -> OrchestrationResult:
    details = dict(latest_audit.details) if latest_audit is not None else {}
    raw_checks = details.get("checks", [])
    checks = tuple(
        CheckResult(
            check_name=str(item["check_name"]),
            passed=bool(item["passed"]),
            explanation=str(item["explanation"]),
        )
        for item in raw_checks
    )
    reasons = tuple(str(r) for r in details.get("reasons", []))
    raw_checked_at = details.get("checked_at")
    checked_at = (
        datetime.fromisoformat(raw_checked_at)
        if isinstance(raw_checked_at, str)
        else (existing_request.completed_at or existing_request.created_at)
    )
    decision = (
        AdmissionDecision(existing_request.decision)
        if existing_request.decision is not None
        else AdmissionDecision.REJECT
    )
    verified_version = str(
        details.get("verified_memory_version", existing_request.expected_memory_version)
    )
    raw_snapshot_id = details.get("snapshot_id")
    snapshot_id = (
        uuid.UUID(raw_snapshot_id) if isinstance(raw_snapshot_id, str) else None
    )
    created_revision_ids = tuple(
        uuid.UUID(rev_id)
        for rev_id in details.get("created_revision_ids", [])
        if isinstance(rev_id, str)
    )

    verification = VerificationResult(
        request_id=str(existing_request.request_id),
        decision=decision,
        checks=checks,
        reasons=reasons,
        checked_at=checked_at,
        verified_memory_version=verified_version,
    )
    return OrchestrationResult(
        verification=verification,
        request_id=existing_request.request_id,
        agent_id=existing_request.agent_id,
        idempotency_key=existing_request.idempotency_key,
        status=existing_request.status,
        resulting_memory_version=existing_request.resulting_memory_version,
        snapshot_id=snapshot_id,
        created_revision_ids=created_revision_ids,
        audit_event_id=latest_audit.event_id if latest_audit is not None else None,
        replayed=True,
    )


class VerificationOrchestrator:
    """Orchestrates verification and atomic PostgreSQL persistence for updates."""

    def __init__(
        self,
        repository: MemoryRepository,
        verifier: Verifier | None = None,
    ) -> None:
        self._repository = repository
        self._verifier: Verifier = verifier or DefaultMemoryVerifier()

    def process_request(
        self,
        request: VerificationRequest,
        *,
        new_version: str,
    ) -> OrchestrationResult:
        """Verify and durably persist ``request`` inside a single transaction.

        - Repeated ``(agent_id, idempotency_key)`` returns the previously
          persisted outcome with ``replayed=True`` without re-applying updates.
        - Stale ``expected_memory_version`` is persisted as ``REJECT`` without
          modifying active memory or the agent's current version.
        - ``COMMIT`` applies approved updates, persists evidence, operations,
          new immutable revisions, snapshot, CAS version bump, and audit event
          atomically.
        - ``REJECT`` and ``QUARANTINE`` persist the request, operations, checks,
          reasons, and audit event without changing active memory.
        """
        clean_new_version = _require_non_blank(new_version, field_name="new_version")
        agent_uuid = resolve_agent_id(request.agent_id)
        request_uuid = resolve_scoped_id(agent_uuid, "request", request.request_id)
        clean_key = _require_non_blank(
            request.idempotency_key,
            field_name="idempotency_key",
        )
        now = _utc_now()

        normalized_request, normalized_pairs = _normalize_request(
            request,
            agent_uuid,
            request_uuid,
        )

        with self._repository.transaction() as session:
            # 1. Serialize concurrent requests for the same agent.
            agent = self._repository._lock_agent_in_session(session, agent_uuid)

            # 2. Idempotent retry check while holding the agent row lock.
            existing_request = self._repository._find_request_in_session(
                session,
                agent_uuid,
                clean_key,
            )
            if existing_request is not None:
                latest_audit = self._repository._latest_audit_event_in_session(
                    session,
                    agent_uuid,
                    existing_request.request_id,
                )
                replay = _reconstruct_replay_result(existing_request, latest_audit)
                logger.info(
                    "Replayed verification request agent_id=%s request_id=%s decision=%s",
                    agent_uuid,
                    replay.request_id,
                    replay.verification.decision.value,
                )
                return replay

            # 3. Optimistic concurrency check against locked current version.
            if agent.current_memory_version != request.expected_memory_version:
                stale_result = _build_stale_version_result(
                    request_uuid=request_uuid,
                    expected_version=request.expected_memory_version,
                    current_version=agent.current_memory_version,
                    checked_at=now,
                )
                audit_row = self._repository._record_non_commit_in_session(
                    session,
                    agent_uuid=agent_uuid,
                    request_uuid=request_uuid,
                    idempotency_key=clean_key,
                    expected_memory_version=request.expected_memory_version,
                    current_memory_version=agent.current_memory_version,
                    decision=AdmissionDecision.REJECT,
                    normalized_pairs=normalized_pairs,
                    audit_details=_serialize_verification_for_audit(
                        stale_result,
                        normalized_request,
                    ),
                    now=now,
                )
                logger.info(
                    "Rejected stale verification request agent_id=%s request_id=%s expected=%s current=%s",
                    agent_uuid,
                    request_uuid,
                    request.expected_memory_version,
                    agent.current_memory_version,
                )
                return OrchestrationResult(
                    verification=stale_result,
                    request_id=request_uuid,
                    agent_id=agent_uuid,
                    idempotency_key=clean_key,
                    status="completed",
                    resulting_memory_version=None,
                    snapshot_id=None,
                    created_revision_ids=(),
                    audit_event_id=audit_row.event_id,
                    replayed=False,
                )

            # 4. Load authoritative snapshot from PostgreSQL.
            _, current_rev_rows = _load_snapshot_with_revisions(
                session,
                agent_uuid,
                agent.current_memory_version,
            )
            current_snapshot = MemorySnapshot(
                version=agent.current_memory_version,
                memories=tuple(_to_memory_record(row) for row in current_rev_rows.values()),
            )

            # 5. Execute verification and enforce incomplete-context safety guard.
            verification = self._verifier.verify(normalized_request, current_snapshot)
            verification = _enforce_incomplete_context_guard(
                verification,
                normalized_request,
            )
            audit_meta = _serialize_verification_for_audit(
                verification,
                normalized_request,
            )

            # 6. Persist outcome matching the verified decision atomically.
            if verification.decision == AdmissionDecision.COMMIT:
                committed = self._repository._commit_update_in_session(
                    session,
                    agent_uuid=agent_uuid,
                    request_uuid=request_uuid,
                    idempotency_key=clean_key,
                    expected_memory_version=request.expected_memory_version,
                    new_version=clean_new_version,
                    current_rev_rows=current_rev_rows,
                    current_snapshot=current_snapshot,
                    normalized_pairs=normalized_pairs,
                    evidence=request.evidence,
                    now=now,
                    extra_audit_details=audit_meta,
                )
                logger.info(
                    "Committed verification request agent_id=%s request_id=%s version=%s->%s",
                    agent_uuid,
                    request_uuid,
                    request.expected_memory_version,
                    clean_new_version,
                )
                return OrchestrationResult(
                    verification=verification,
                    request_id=committed.request_id,
                    agent_id=committed.agent_id,
                    idempotency_key=committed.idempotency_key,
                    status=committed.status,
                    resulting_memory_version=committed.resulting_memory_version,
                    snapshot_id=committed.snapshot_id,
                    created_revision_ids=committed.created_revision_ids,
                    audit_event_id=committed.audit_event_id,
                    replayed=False,
                )

            audit_row = self._repository._record_non_commit_in_session(
                session,
                agent_uuid=agent_uuid,
                request_uuid=request_uuid,
                idempotency_key=clean_key,
                expected_memory_version=request.expected_memory_version,
                current_memory_version=agent.current_memory_version,
                decision=verification.decision,
                normalized_pairs=normalized_pairs,
                audit_details=audit_meta,
                now=now,
            )
            logger.info(
                "Persisted non-commit verification request agent_id=%s request_id=%s decision=%s",
                agent_uuid,
                request_uuid,
                verification.decision.value,
            )
            return OrchestrationResult(
                verification=verification,
                request_id=request_uuid,
                agent_id=agent_uuid,
                idempotency_key=clean_key,
                status="completed",
                resulting_memory_version=None,
                snapshot_id=None,
                created_revision_ids=(),
                audit_event_id=audit_row.event_id,
                replayed=False,
            )
