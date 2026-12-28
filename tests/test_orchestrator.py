"""Verification unit tests and PostgreSQL integration tests for VerificationOrchestrator.

PostgreSQL integration tests run only when ``TEST_DATABASE_URL`` is explicitly
set so destructive setup/teardown never touches ``DATABASE_URL``.
"""

from __future__ import annotations

import logging
import os
import threading
import traceback
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text

from gated_sleep.db.database import create_db_engine, create_session_factory
from gated_sleep.db.identifiers import resolve_scoped_id
from gated_sleep.db.models import (
    AuditEventRow,
    EvidenceRow,
    MemoryRevisionRow,
    MemorySnapshotRow,
    UpdateOperationRow,
    UpdateRequestRow,
)
from gated_sleep.db.repository import MemoryRepository
from gated_sleep.models import (
    AdmissionDecision,
    CheckResult,
    ContextCompleteness,
    ContextManifest,
    EvidenceRecord,
    EvidenceType,
    MemoryPayload,
    MemoryRecord,
    MemoryStatus,
    MemoryUpdate,
    UpdateOperation,
    VerificationRequest,
    VerificationResult,
)
from gated_sleep.orchestrator import (
    VerificationOrchestrator,
    _enforce_incomplete_context_guard,
)
from gated_sleep.state import MemorySnapshot
from gated_sleep.verification import DefaultMemoryVerifier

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


def _build_request(
    *,
    agent_id: str = "agent-001",
    request_id: str = "req-001",
    idempotency_key: str = "idem-001",
    expected_version: str = "v1",
    memory_id: str = "memory-001",
    evidence_id: str = "evidence-001",
    evidence_content: str = "Customer requested quarterly billing.",
    operation: UpdateOperation = UpdateOperation.REPLACE,
    target_memory_id: str | None = "memory-001",
    new_memory_id: str | None = None,
    proposed_value: str = "Quarterly billing",
    completeness: ContextCompleteness = ContextCompleteness.COMPLETE,
    omitted_memory_count: int = 0,
    update_id: str = "upd-001",
    current_status: MemoryStatus = MemoryStatus.ACTIVE,
) -> VerificationRequest:
    evidence = EvidenceRecord(
        evidence_id=evidence_id,
        evidence_type=EvidenceType.CONVERSATION,
        content=evidence_content,
        source_reference="chat://session-42",
    )
    current_memory = MemoryRecord(
        memory_id=memory_id,
        subject="Customer",
        predicate="billing_preference",
        value="Monthly billing",
        scope="General preference",
        status=current_status,
        evidence_ids=(evidence_id,),
    )
    proposed = (
        None
        if operation == UpdateOperation.ARCHIVE
        else MemoryPayload(
            subject="Customer",
            predicate="billing_preference",
            value=proposed_value,
            scope="General preference",
        )
    )
    update = MemoryUpdate(
        update_id=update_id,
        operation=operation,
        target_memory_id=target_memory_id,
        new_memory_id=new_memory_id,
        proposed_memory=proposed,
        evidence_ids=[evidence_id],
        rationale="Updated per customer request.",
    )
    manifest = ContextManifest(
        snapshot_id="snap-v1",
        memory_version=expected_version,
        scope_description="Customer billing memories",
        included_memory_ids=(memory_id,),
        completeness=completeness,
        omitted_memory_count=omitted_memory_count,
    )
    return VerificationRequest(
        request_id=request_id,
        idempotency_key=idempotency_key,
        agent_id=agent_id,
        expected_memory_version=expected_version,
        context_manifest=manifest,
        current_memories=(current_memory,),
        evidence=(evidence,),
        updates=(update,),
    )


class _AlwaysCommitVerifier:
    """Test double that attempts to COMMIT regardless of context completeness."""

    def verify(
        self,
        request: VerificationRequest,
        snapshot: MemorySnapshot,
    ) -> VerificationResult:
        return VerificationResult(
            request_id=request.request_id,
            decision=AdmissionDecision.COMMIT,
            checks=(
                CheckResult(
                    check_name="always_commit",
                    passed=True,
                    explanation="Custom verifier approved.",
                ),
            ),
            reasons=(),
            verified_memory_version=snapshot.version,
        )


# ---------------------------------------------------------------------------
# Always-run pure domain unit tests (no database required)
# ---------------------------------------------------------------------------


def test_default_verifier_commits_valid_complete_request():
    request = _build_request()
    snapshot = MemorySnapshot(version="v1", memories=request.current_memories)
    result = DefaultMemoryVerifier().verify(request, snapshot)

    assert result.decision == AdmissionDecision.COMMIT
    assert result.reasons == ()
    assert all(check.passed for check in result.checks)


def test_default_verifier_rejects_stale_version():
    request = _build_request(expected_version="v1")
    snapshot = MemorySnapshot(version="v2", memories=request.current_memories)
    result = DefaultMemoryVerifier().verify(request, snapshot)

    assert result.decision == AdmissionDecision.REJECT
    assert any(
        check.check_name == "version_match" and not check.passed
        for check in result.checks
    )


def test_default_verifier_rejects_inapplicable_update():
    request = _build_request(current_status=MemoryStatus.ARCHIVED)
    snapshot = MemorySnapshot(version="v1", memories=request.current_memories)
    result = DefaultMemoryVerifier().verify(request, snapshot)

    assert result.decision == AdmissionDecision.REJECT
    assert any(
        check.check_name == "update_applicability" and not check.passed
        for check in result.checks
    )


@pytest.mark.parametrize(
    ("completeness", "omitted_count"),
    [
        (ContextCompleteness.PARTIAL, 0),
        (ContextCompleteness.UNKNOWN, 0),
        (ContextCompleteness.COMPLETE, 2),
    ],
)
def test_default_verifier_quarantines_incomplete_context(completeness, omitted_count):
    request = _build_request(
        completeness=completeness,
        omitted_memory_count=omitted_count,
    )
    snapshot = MemorySnapshot(version="v1", memories=request.current_memories)
    result = DefaultMemoryVerifier().verify(request, snapshot)

    assert result.decision == AdmissionDecision.QUARANTINE
    assert result.reasons
    assert any(
        check.check_name == "context_completeness" and not check.passed
        for check in result.checks
    )


def test_incomplete_context_guard_overrides_permissive_commit():
    request = _build_request(completeness=ContextCompleteness.UNKNOWN)
    snapshot = MemorySnapshot(version="v1", memories=request.current_memories)
    unsafe = _AlwaysCommitVerifier().verify(request, snapshot)

    guarded = _enforce_incomplete_context_guard(unsafe, request)
    assert guarded.decision == AdmissionDecision.QUARANTINE
    assert any(
        check.check_name == "context_completeness_guard" and not check.passed
        for check in guarded.checks
    )


# ---------------------------------------------------------------------------
# PostgreSQL integration tests (require isolated TEST_DATABASE_URL)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def test_db_url() -> str:
    url = _test_database_url()
    if url is None:
        pytest.skip("TEST_DATABASE_URL is not set; skipping orchestrator integration tests.")
    if not url.startswith("postgresql+psycopg://"):
        pytest.fail("TEST_DATABASE_URL must use postgresql+psycopg://")
    return url


@pytest.fixture(scope="module")
def orch_engine(test_db_url: str):
    cfg = _alembic_config(test_db_url)
    command.upgrade(cfg, "head")

    engine = create_db_engine(
        test_db_url,
        engine_kwargs={"pool_size": 5, "max_overflow": 5},
    )
    try:
        yield engine
    finally:
        engine.dispose()


_TRUNCATE_ADVISORY_LOCK_ID = 7429103847291042


@pytest.fixture()
def repo_and_orchestrator(orch_engine) -> tuple[MemoryRepository, VerificationOrchestrator]:
    with orch_engine.begin() as conn:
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
    repo = MemoryRepository(create_session_factory(orch_engine))
    orchestrator = VerificationOrchestrator(repo)
    return repo, orchestrator


def _seed_v1(repo: MemoryRepository, agent_id: str = "agent-001") -> tuple[uuid.UUID, uuid.UUID]:
    agent = repo.create_agent(agent_id, initial_version="v1")
    seed_record = MemoryRecord(
        memory_id="memory-001",
        subject="Customer",
        predicate="billing_preference",
        value="Monthly billing",
        scope="General preference",
        status=MemoryStatus.ACTIVE,
        evidence_ids=("evidence-seed",),
    )
    repo.save_snapshot(agent_id, "v1", [seed_record])
    memory_uuid = resolve_scoped_id(agent.agent_id, "memory", "memory-001")
    return agent.agent_id, memory_uuid


def test_successful_commit_persists_all_artifacts(repo_and_orchestrator, caplog):
    repo, orchestrator = repo_and_orchestrator
    agent_uuid, memory_uuid = _seed_v1(repo)
    secret_evidence_text = "SENSITIVE_CUSTOMER_QUOTE_DO_NOT_LOG"
    request = _build_request(evidence_content=secret_evidence_text)

    with caplog.at_level(logging.INFO, logger="gated_sleep.orchestrator"):
        result = orchestrator.process_request(request, new_version="v2")

    assert result.replayed is False
    assert result.verification.decision == AdmissionDecision.COMMIT
    assert result.resulting_memory_version == "v2"
    assert result.snapshot_id is not None
    assert len(result.created_revision_ids) == 1
    assert result.audit_event_id is not None

    # Active agent version and snapshot updated.
    assert repo.get_agent("agent-001").current_memory_version == "v2"
    snap_v2 = repo.get_snapshot("agent-001", "v2")
    assert snap_v2 is not None
    assert snap_v2.snapshot_id == result.snapshot_id
    assert snap_v2.snapshot.get_memory(str(memory_uuid)).value == "Quarterly billing"

    # Request, operation, evidence, and audit persisted in agreement.
    persisted_req = repo.get_update_request("agent-001", "idem-001")
    assert persisted_req is not None
    assert persisted_req.decision == AdmissionDecision.COMMIT.value
    assert persisted_req.resulting_memory_version == "v2"

    with repo.transaction() as session:
        ev_uuid = resolve_scoped_id(agent_uuid, "evidence", "evidence-001")
        ev_row = session.get(EvidenceRow, ev_uuid)
        assert ev_row is not None
        assert ev_row.content == secret_evidence_text
        assert ev_row.evidence_type == EvidenceType.CONVERSATION.value

        ops = session.scalars(
            select(UpdateOperationRow).where(
                UpdateOperationRow.request_id == result.request_id
            )
        ).all()
        assert len(ops) == 1

    events = repo.get_audit_events("agent-001", request_id="req-001")
    assert len(events) == 1
    assert events[0].event_type == "update_request.committed"
    assert events[0].details["decision"] == "commit"
    assert events[0].details["resulting_memory_version"] == "v2"
    assert events[0].details["checks"]
    assert secret_evidence_text not in str(events[0].details)
    assert secret_evidence_text not in caplog.text


def test_reject_persists_decision_without_changing_active_memory(repo_and_orchestrator):
    repo, orchestrator = repo_and_orchestrator
    _, memory_uuid = _seed_v1(repo)

    # First archive memory-001 so the next REPLACE request fails update applicability.
    archive_req = _build_request(
        request_id="req-archive",
        idempotency_key="idem-archive",
        operation=UpdateOperation.ARCHIVE,
        target_memory_id="memory-001",
    )
    archived_outcome = orchestrator.process_request(archive_req, new_version="v2")
    assert archived_outcome.verification.decision == AdmissionDecision.COMMIT

    reject_req = _build_request(
        request_id="req-reject",
        idempotency_key="idem-reject",
        expected_version="v2",
        operation=UpdateOperation.REPLACE,
        target_memory_id="memory-001",
        proposed_value="Should not commit",
    )
    result = orchestrator.process_request(reject_req, new_version="v3")

    assert result.verification.decision == AdmissionDecision.REJECT
    assert result.verification.reasons
    assert result.resulting_memory_version is None
    assert result.snapshot_id is None
    assert result.replayed is False

    # Active memory remains at v2 and archived.
    assert repo.get_agent("agent-001").current_memory_version == "v2"
    assert repo.get_snapshot("agent-001", "v3") is None
    assert repo.get_snapshot("agent-001", "v2").snapshot.get_memory(str(memory_uuid)).status == MemoryStatus.ARCHIVED

    # Request and audit event record REJECT decision with checks & reasons.
    persisted_req = repo.get_update_request("agent-001", "idem-reject")
    assert persisted_req is not None
    assert persisted_req.decision == AdmissionDecision.REJECT.value
    assert persisted_req.resulting_memory_version is None

    events = repo.get_audit_events("agent-001", request_id="req-reject")
    assert len(events) == 1
    assert events[0].event_type == "update_request.rejected"
    assert events[0].details["decision"] == "reject"
    assert events[0].details["reasons"]
    assert any(not c["passed"] for c in events[0].details["checks"])


def test_quarantine_blocks_commit_even_with_permissive_verifier(repo_and_orchestrator):
    repo, _ = repo_and_orchestrator
    _, memory_uuid = _seed_v1(repo)
    orchestrator = VerificationOrchestrator(repo, verifier=_AlwaysCommitVerifier())

    quarantine_req = _build_request(
        request_id="req-quarantine",
        idempotency_key="idem-quarantine",
        completeness=ContextCompleteness.PARTIAL,
        omitted_memory_count=1,
    )
    result = orchestrator.process_request(quarantine_req, new_version="v2")

    assert result.verification.decision == AdmissionDecision.QUARANTINE
    assert result.resulting_memory_version is None
    assert result.snapshot_id is None
    assert repo.get_agent("agent-001").current_memory_version == "v1"
    assert repo.get_snapshot("agent-001", "v2") is None
    assert repo.get_snapshot("agent-001", "v1").snapshot.get_memory(str(memory_uuid)).value == "Monthly billing"

    persisted_req = repo.get_update_request("agent-001", "idem-quarantine")
    assert persisted_req is not None
    assert persisted_req.decision == AdmissionDecision.QUARANTINE.value
    assert persisted_req.resulting_memory_version is None

    events = repo.get_audit_events("agent-001", request_id="req-quarantine")
    assert len(events) == 1
    assert events[0].event_type == "update_request.quarantined"
    assert events[0].details["context_completeness"] == "partial"
    assert events[0].details["omitted_memory_count"] == 1


def test_duplicate_request_replays_original_outcome(repo_and_orchestrator):
    repo, orchestrator = repo_and_orchestrator
    _seed_v1(repo)

    request = _build_request(
        request_id="req-dup",
        idempotency_key="idem-dup",
        expected_version="v1",
    )
    first = orchestrator.process_request(request, new_version="v2")
    retry = orchestrator.process_request(
        _build_request(
            request_id="req-dup-retry",
            idempotency_key="idem-dup",
            expected_version="v1",
        ),
        new_version="v3",
    )

    assert first.replayed is False
    assert retry.replayed is True
    assert retry.request_id == first.request_id
    assert retry.snapshot_id == first.snapshot_id
    assert retry.resulting_memory_version == "v2"
    assert retry.verification.decision == AdmissionDecision.COMMIT
    assert retry.audit_event_id == first.audit_event_id
    assert repo.get_agent("agent-001").current_memory_version == "v2"
    assert repo.get_snapshot("agent-001", "v3") is None


def test_stale_version_rejection_preserves_active_memory(repo_and_orchestrator):
    repo, orchestrator = repo_and_orchestrator
    _seed_v1(repo)

    # Advance agent to v2.
    first = orchestrator.process_request(
        _build_request(request_id="req-v2", idempotency_key="idem-v2", expected_version="v1"),
        new_version="v2",
    )
    assert first.verification.decision == AdmissionDecision.COMMIT

    # Submit stale request expecting v1.
    stale = orchestrator.process_request(
        _build_request(request_id="req-stale", idempotency_key="idem-stale", expected_version="v1"),
        new_version="v3",
    )
    assert stale.verification.decision == AdmissionDecision.REJECT
    assert stale.resulting_memory_version is None
    assert repo.get_agent("agent-001").current_memory_version == "v2"
    assert repo.get_snapshot("agent-001", "v3") is None

    events = repo.get_audit_events("agent-001", request_id="req-stale")
    assert len(events) == 1
    assert events[0].event_type == "update_request.rejected"
    assert events[0].details["current_memory_version"] == "v2"
    assert events[0].details["expected_memory_version"] == "v1"


def test_atomic_rollback_on_persistence_failure(repo_and_orchestrator):
    repo, orchestrator = repo_and_orchestrator
    _seed_v1(repo)

    request = _build_request(request_id="req-rollback", idempotency_key="idem-rollback")

    # Fail right after the snapshot/CAS write when inserting the audit event.
    with patch.object(
        AuditEventRow,
        "__init__",
        side_effect=RuntimeError("simulated audit failure"),
    ):
        with pytest.raises(RuntimeError, match="simulated audit failure"):
            orchestrator.process_request(request, new_version="v2")

    assert repo.get_agent("agent-001").current_memory_version == "v1"
    assert repo.get_snapshot("agent-001", "v2") is None
    assert repo.get_update_request("agent-001", "idem-rollback") is None
    assert repo.get_audit_events("agent-001") == ()
    assert len(repo.get_memory_history("agent-001", "memory-001")) == 1

    with repo.transaction() as session:
        ev_count = len(session.scalars(select(EvidenceRow)).all())
        req_count = len(session.scalars(select(UpdateRequestRow)).all())
        snap_count = len(session.scalars(select(MemorySnapshotRow)).all())
        rev_count = len(session.scalars(select(MemoryRevisionRow)).all())
        assert ev_count == 0
        assert req_count == 0
        assert snap_count == 1
        assert rev_count == 1


def test_snapshot_and_revision_history_preserved_across_commits(repo_and_orchestrator):
    repo, orchestrator = repo_and_orchestrator
    _, memory_uuid = _seed_v1(repo)

    orchestrator.process_request(
        _build_request(
            request_id="req-r2",
            idempotency_key="idem-r2",
            expected_version="v1",
            proposed_value="Quarterly billing",
            evidence_id="ev-r2",
        ),
        new_version="v2",
    )
    orchestrator.process_request(
        _build_request(
            request_id="req-r3",
            idempotency_key="idem-r3",
            expected_version="v2",
            operation=UpdateOperation.SUPERSEDE,
            target_memory_id="memory-001",
            new_memory_id="memory-002",
            proposed_value="Annual billing",
            evidence_id="ev-r3",
        ),
        new_version="v3",
    )

    assert repo.get_snapshot("agent-001", "v1").snapshot.get_memory(str(memory_uuid)).value == "Monthly billing"
    assert repo.get_snapshot("agent-001", "v2").snapshot.get_memory(str(memory_uuid)).value == "Quarterly billing"
    assert repo.get_snapshot("agent-001", "v3").snapshot.get_memory(str(memory_uuid)).status == MemoryStatus.SUPERSEDED

    history = repo.get_memory_history("agent-001", "memory-001")
    assert [entry.record.value for entry in history] == [
        "Monthly billing",
        "Quarterly billing",
        "Quarterly billing",
    ]
    assert [entry.record.status for entry in history] == [
        MemoryStatus.ACTIVE,
        MemoryStatus.ACTIVE,
        MemoryStatus.SUPERSEDED,
    ]


def test_concurrent_requests_serialize_and_reject_loser(repo_and_orchestrator):
    repo, orchestrator = repo_and_orchestrator
    _seed_v1(repo)

    barrier = threading.Barrier(2)
    results = []
    errors: list[tuple[Exception, str]] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        req = _build_request(
            request_id=f"req-race-{idx}",
            idempotency_key=f"idem-race-{idx}",
            expected_version="v1",
            evidence_id=f"ev-race-{idx}",
            proposed_value=f"Option-{idx}",
            update_id=f"upd-race-{idx}",
        )
        try:
            barrier.wait(timeout=30)
            res = orchestrator.process_request(req, new_version=f"v2-{idx}")
            with lock:
                results.append(res)
        except Exception as exc:
            barrier.abort()
            with lock:
                errors.append((exc, traceback.format_exc()))

    t1 = threading.Thread(target=worker, args=(1,), name="orch-race-1")
    t2 = threading.Thread(target=worker, args=(2,), name="orch-race-2")
    t1.start()
    t2.start()
    try:
        t1.join(timeout=60)
        t2.join(timeout=60)
    finally:
        for thread in (t1, t2):
            if thread.is_alive():
                thread.join(timeout=30)

    alive = [t.name for t in (t1, t2) if t.is_alive()]
    assert not alive, f"Concurrent worker thread(s) did not finish before timeout: {alive}"

    error_report = "\n".join(
        f"{type(exc).__name__}: {exc}\n{tb}" for exc, tb in errors
    )
    assert not errors, f"Unexpected worker error(s):\n{error_report}"
    assert len(results) == 2

    committed = [r for r in results if r.verification.decision == AdmissionDecision.COMMIT]
    rejected = [r for r in results if r.verification.decision == AdmissionDecision.REJECT]

    assert len(committed) == 1
    assert len(rejected) == 1
    assert repo.get_agent("agent-001").current_memory_version == committed[0].resulting_memory_version
    assert rejected[0].resulting_memory_version is None
    assert len(repo.get_audit_events("agent-001")) == 2
