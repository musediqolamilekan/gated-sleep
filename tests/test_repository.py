"""Identifier unit tests and PostgreSQL integration tests for MemoryRepository.

PostgreSQL integration tests run only when ``TEST_DATABASE_URL`` is explicitly
set so destructive setup/teardown never touches ``DATABASE_URL``.
"""

from __future__ import annotations

import os
import threading
import traceback
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from gated_sleep.db.database import create_db_engine, create_session_factory
from gated_sleep.db.exceptions import (
    AgentAlreadyExistsError,
    DuplicateRequestError,
    StaleVersionError,
)
from gated_sleep.db.identifiers import (
    resolve_agent_id,
    resolve_optional_scoped_id,
    resolve_scoped_id,
    resolve_update_id,
)
from gated_sleep.db.repository import MemoryRepository, _normalize_update
from gated_sleep.models import (
    AdmissionDecision,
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
)
from gated_sleep.update_engine import MemoryUpdateError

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
# Always-run unit tests for deterministic domain ID -> UUID resolution
# ---------------------------------------------------------------------------


def test_resolve_agent_id_passes_through_uuid():
    raw_uuid = uuid.uuid4()
    assert resolve_agent_id(raw_uuid) == raw_uuid
    assert resolve_agent_id(str(raw_uuid)) == raw_uuid


def test_resolve_agent_id_is_deterministic_for_strings():
    first = resolve_agent_id("agent-001")
    second = resolve_agent_id("  agent-001  ")
    assert isinstance(first, uuid.UUID)
    assert first == second
    assert first != resolve_agent_id("agent-002")


def test_resolve_scoped_id_isolates_agents_and_kinds():
    agent_a = resolve_agent_id("agent-a")
    agent_b = resolve_agent_id("agent-b")

    mem_a = resolve_scoped_id(agent_a, "memory", "memory-001")
    mem_a_repeat = resolve_scoped_id(agent_a, "memory", "memory-001")
    mem_b = resolve_scoped_id(agent_b, "memory", "memory-001")
    ev_a = resolve_scoped_id(agent_a, "evidence", "memory-001")

    assert mem_a == mem_a_repeat
    assert mem_a != mem_b
    assert mem_a != ev_a


def test_resolve_optional_scoped_id_preserves_none():
    agent_uuid = resolve_agent_id("agent-a")
    assert resolve_optional_scoped_id(agent_uuid, "memory", None) is None
    assert resolve_optional_scoped_id(agent_uuid, "memory", "mem-1") == resolve_scoped_id(
        agent_uuid,
        "memory",
        "mem-1",
    )


def test_resolve_identifier_rejects_blank_and_non_string():
    with pytest.raises(ValueError, match="must not be empty"):
        resolve_agent_id("   ")
    with pytest.raises(TypeError, match="must be a string"):
        resolve_agent_id(123)  # type: ignore[arg-type]


def test_resolve_update_id_distinct_deterministic_and_isolated():
    agent_a = resolve_agent_id("agent-a")
    agent_b = resolve_agent_id("agent-b")
    req_1 = resolve_scoped_id(agent_a, "request", "req-001")
    req_2 = resolve_scoped_id(agent_a, "request", "req-002")
    req_b1 = resolve_scoped_id(agent_b, "request", "req-001")

    # Different update IDs for the same agent/request produce different UUIDs.
    upd_1 = resolve_update_id(agent_a, req_1, "upd-001")
    upd_2 = resolve_update_id(agent_a, req_1, "upd-002")
    assert upd_1 != upd_2

    # Same update ID is deterministic across repeated calls.
    assert upd_1 == resolve_update_id(agent_a, req_1, "upd-001")
    assert upd_1 == resolve_update_id(agent_a, req_1, "  upd-001  ")

    # Same local update label in a DIFFERENT request does not collide.
    upd_req2 = resolve_update_id(agent_a, req_2, "upd-001")
    assert upd_1 != upd_req2

    # Different agents remain isolated.
    upd_b1 = resolve_update_id(agent_b, req_b1, "upd-001")
    assert upd_1 != upd_b1

    # Explicit UUIDs pass through unchanged.
    raw_uuid = uuid.uuid4()
    assert resolve_update_id(agent_a, req_1, raw_uuid) == raw_uuid
    assert resolve_update_id(agent_a, req_1, str(raw_uuid)) == raw_uuid

    # Blank or non-string update IDs raise explicit errors.
    with pytest.raises(ValueError, match="update_id must not be empty"):
        resolve_update_id(agent_a, req_1, "   ")
    with pytest.raises(TypeError, match="update_id must be a string"):
        resolve_update_id(agent_a, req_1, 42)  # type: ignore[arg-type]


def test_normalize_update_produces_distinct_uuids_for_batch_operations():
    agent_uuid = resolve_agent_id("agent-001")
    req_uuid = resolve_scoped_id(agent_uuid, "request", "req-batch")
    op_1 = MemoryUpdate(
        update_id="upd-001",
        operation=UpdateOperation.CREATE,
        new_memory_id="memory-002",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="city",
            value="Berlin",
            scope="Profile",
        ),
        evidence_ids=["ev-1"],
    )
    op_2 = MemoryUpdate(
        update_id="upd-002",
        operation=UpdateOperation.ARCHIVE,
        target_memory_id="memory-001",
        evidence_ids=["ev-1"],
    )

    _, uuid_1, _, _ = _normalize_update(agent_uuid, op_1, request_uuid=req_uuid)
    _, uuid_2, _, _ = _normalize_update(agent_uuid, op_2, request_uuid=req_uuid)
    assert uuid_1 != uuid_2
    assert uuid_1 == _normalize_update(agent_uuid, op_1, request_uuid=req_uuid)[1]

    # Reusing "upd-001" under a different request produces a distinct UUID.
    other_req_uuid = resolve_scoped_id(agent_uuid, "request", "req-other")
    _, uuid_other_req, _, _ = _normalize_update(agent_uuid, op_1, request_uuid=other_req_uuid)
    assert uuid_1 != uuid_other_req


# ---------------------------------------------------------------------------
# PostgreSQL integration tests (require isolated TEST_DATABASE_URL)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def test_db_url() -> str:
    url = _test_database_url()
    if url is None:
        pytest.skip("TEST_DATABASE_URL is not set; skipping repository integration tests.")
    if not url.startswith("postgresql+psycopg://"):
        pytest.fail("TEST_DATABASE_URL must use postgresql+psycopg://")
    return url


@pytest.fixture(scope="module")
def repo_engine(test_db_url: str):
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


def _truncate_tables(engine) -> None:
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


@pytest.fixture()
def repo(repo_engine) -> MemoryRepository:
    _truncate_tables(repo_engine)
    return MemoryRepository(create_session_factory(repo_engine))


def _seed_agent_with_v1(
    repo: MemoryRepository,
    agent_id: str = "agent-001",
    memory_id: str = "memory-001",
) -> tuple[uuid.UUID, uuid.UUID]:
    agent = repo.create_agent(agent_id, initial_version="v1")
    seed_record = MemoryRecord(
        memory_id=memory_id,
        subject="Customer",
        predicate="billing_preference",
        value="Monthly billing",
        scope="General preference",
        evidence_ids=("evidence-seed",),
    )
    repo.save_snapshot(agent_id, "v1", [seed_record])
    memory_uuid = resolve_scoped_id(agent.agent_id, "memory", memory_id)
    return agent.agent_id, memory_uuid


def test_agent_creation_and_retrieval(repo: MemoryRepository):
    created = repo.create_agent("agent-001", initial_version="v1")
    fetched = repo.get_agent("agent-001")

    assert fetched is not None
    assert fetched.agent_id == created.agent_id
    assert fetched.current_memory_version == "v1"
    assert repo.get_agent("missing-agent") is None

    with pytest.raises(AgentAlreadyExistsError):
        repo.create_agent("agent-001", initial_version="v1")


def test_snapshot_creation_and_retrieval(repo: MemoryRepository):
    agent_uuid, memory_uuid = _seed_agent_with_v1(repo)

    fetched_default = repo.get_snapshot("agent-001")
    fetched_explicit = repo.get_snapshot("agent-001", "v1")

    assert fetched_default is not None
    assert fetched_explicit is not None
    assert fetched_default.snapshot_id == fetched_explicit.snapshot_id
    assert fetched_default.agent_id == agent_uuid
    assert fetched_default.version == "v1"
    assert fetched_default.snapshot.version == "v1"
    assert len(fetched_default.snapshot.memories) == 1
    assert fetched_default.snapshot.memories[0].memory_id == str(memory_uuid)
    assert fetched_default.snapshot.memories[0].value == "Monthly billing"
    assert repo.get_snapshot("agent-001", "v999") is None


def test_memory_revision_history_is_preserved(repo: MemoryRepository):
    repo.create_agent("agent-001", initial_version="v1")
    first = MemoryRecord(
        memory_id="memory-001",
        subject="Customer",
        predicate="tier",
        value="Standard",
        scope="Account",
    )
    second = MemoryRecord(
        memory_id="memory-001",
        subject="Customer",
        predicate="tier",
        value="Enterprise",
        scope="Account",
    )

    rev_1 = repo.save_revision("agent-001", first)
    rev_2 = repo.save_revision("agent-001", second)

    history = repo.get_memory_history("agent-001", "memory-001")
    assert len(history) == 2
    assert history[0].revision_id == rev_1.revision_id
    assert history[0].record.value == "Standard"
    assert history[1].revision_id == rev_2.revision_id
    assert history[1].record.value == "Enterprise"


def test_all_four_update_operations_and_history(repo: MemoryRepository):
    agent_uuid, mem1_uuid = _seed_agent_with_v1(repo, "agent-001", "memory-001")
    mem2_uuid = resolve_scoped_id(agent_uuid, "memory", "memory-002")
    mem3_uuid = resolve_scoped_id(agent_uuid, "memory", "memory-003")

    ev_1 = EvidenceRecord(
        evidence_id="ev-1",
        evidence_type=EvidenceType.CONVERSATION,
        content="Customer added bank transfer and switched to quarterly billing.",
    )

    # CREATE + REPLACE in v1 -> v2
    v2_result = repo.apply_batch_updates(
        "agent-001",
        request_id="req-v2",
        idempotency_key="idem-v2",
        expected_memory_version="v1",
        new_version="v2",
        evidence=[ev_1],
        updates=[
            MemoryUpdate(
                update_id="upd-create",
                operation=UpdateOperation.CREATE,
                new_memory_id="memory-002",
                proposed_memory=MemoryPayload(
                    subject="Customer",
                    predicate="payment_method",
                    value="Bank transfer",
                    scope="General preference",
                ),
                evidence_ids=["ev-1"],
            ),
            MemoryUpdate(
                update_id="upd-replace",
                operation=UpdateOperation.REPLACE,
                target_memory_id="memory-001",
                proposed_memory=MemoryPayload(
                    subject="Customer",
                    predicate="billing_preference",
                    value="Quarterly billing",
                    scope="General preference",
                ),
                evidence_ids=["ev-1"],
            ),
        ],
    )
    assert v2_result.decision == AdmissionDecision.COMMIT
    assert v2_result.resulting_memory_version == "v2"

    # SUPERSEDE memory-001 -> memory-003, ARCHIVE memory-002 in v2 -> v3
    ev_2 = EvidenceRecord(
        evidence_id="ev-2",
        evidence_type=EvidenceType.DOCUMENT,
        content="New annual contract signed; bank transfer deprecated.",
    )
    repo.apply_batch_updates(
        "agent-001",
        request_id="req-v3",
        idempotency_key="idem-v3",
        expected_memory_version="v2",
        new_version="v3",
        evidence=[ev_2],
        updates=[
            MemoryUpdate(
                update_id="upd-supersede",
                operation=UpdateOperation.SUPERSEDE,
                target_memory_id="memory-001",
                new_memory_id="memory-003",
                proposed_memory=MemoryPayload(
                    subject="Customer",
                    predicate="billing_preference",
                    value="Annual billing",
                    scope="New contract",
                ),
                evidence_ids=["ev-2"],
            ),
            MemoryUpdate(
                update_id="upd-archive",
                operation=UpdateOperation.ARCHIVE,
                target_memory_id="memory-002",
                evidence_ids=["ev-2"],
            ),
        ],
    )

    agent = repo.get_agent("agent-001")
    assert agent is not None and agent.current_memory_version == "v3"

    # Verify v1 snapshot is completely unchanged.
    snap_v1 = repo.get_snapshot("agent-001", "v1")
    assert snap_v1 is not None
    assert snap_v1.snapshot.get_memory(str(mem1_uuid)).value == "Monthly billing"
    assert snap_v1.snapshot.get_memory(str(mem1_uuid)).status == MemoryStatus.ACTIVE

    # Verify v3 snapshot reflects all four operations.
    snap_v3 = repo.get_snapshot("agent-001", "v3")
    assert snap_v3 is not None
    assert snap_v3.parent_version == "v2"
    assert snap_v3.snapshot.get_memory(str(mem1_uuid)).status == MemoryStatus.SUPERSEDED
    assert snap_v3.snapshot.get_memory(str(mem2_uuid)).status == MemoryStatus.ARCHIVED
    mem3 = snap_v3.snapshot.get_memory(str(mem3_uuid))
    assert mem3 is not None
    assert mem3.value == "Annual billing"
    assert mem3.supersedes_memory_id == str(mem1_uuid)

    # Full revision history preserved: Monthly -> Quarterly -> Superseded.
    history_1 = repo.get_memory_history("agent-001", "memory-001")
    assert [entry.record.value for entry in history_1] == [
        "Monthly billing",
        "Quarterly billing",
        "Quarterly billing",
    ]
    assert [entry.record.status for entry in history_1] == [
        MemoryStatus.ACTIVE,
        MemoryStatus.ACTIVE,
        MemoryStatus.SUPERSEDED,
    ]


def test_atomic_rollback_on_batch_failure(repo: MemoryRepository):
    _seed_agent_with_v1(repo, "agent-001", "memory-001")

    ev = EvidenceRecord(
        evidence_id="ev-rollback",
        evidence_type=EvidenceType.CONVERSATION,
        content="Attempted batch update.",
    )

    with pytest.raises(MemoryUpdateError):
        repo.apply_batch_updates(
            "agent-001",
            request_id="req-fail",
            idempotency_key="idem-fail",
            expected_memory_version="v1",
            new_version="v2",
            evidence=[ev],
            updates=[
                MemoryUpdate(
                    update_id="upd-ok",
                    operation=UpdateOperation.CREATE,
                    new_memory_id="memory-002",
                    proposed_memory=MemoryPayload(
                        subject="Customer",
                        predicate="city",
                        value="Berlin",
                        scope="Profile",
                    ),
                    evidence_ids=["ev-rollback"],
                ),
                MemoryUpdate(
                    update_id="upd-bad",
                    operation=UpdateOperation.ARCHIVE,
                    target_memory_id="missing-memory",
                    evidence_ids=["ev-rollback"],
                ),
            ],
        )

    assert repo.get_agent("agent-001").current_memory_version == "v1"
    assert repo.get_snapshot("agent-001", "v2") is None
    assert repo.get_update_request("agent-001", "idem-fail") is None
    assert repo.get_memory_history("agent-001", "memory-002") == ()
    assert repo.get_audit_events("agent-001") == ()


def test_stale_version_rejection(repo: MemoryRepository):
    _seed_agent_with_v1(repo, "agent-001", "memory-001")
    ev = EvidenceRecord(
        evidence_id="ev-stale",
        evidence_type=EvidenceType.CONVERSATION,
        content="Stale write attempt.",
    )

    with pytest.raises(StaleVersionError):
        repo.apply_batch_updates(
            "agent-001",
            request_id="req-stale",
            idempotency_key="idem-stale",
            expected_memory_version="v0",
            new_version="v2",
            evidence=[ev],
            updates=[
                MemoryUpdate(
                    update_id="upd-stale",
                    operation=UpdateOperation.CREATE,
                    new_memory_id="memory-002",
                    proposed_memory=MemoryPayload(
                        subject="Customer",
                        predicate="city",
                        value="Munich",
                        scope="Profile",
                    ),
                    evidence_ids=["ev-stale"],
                ),
            ],
        )

    assert repo.get_agent("agent-001").current_memory_version == "v1"
    assert repo.get_update_request("agent-001", "idem-stale") is None


def test_concurrent_update_protection(repo: MemoryRepository):
    _seed_agent_with_v1(repo, "agent-001", "memory-001")
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, object, str | None]] = []
    outcomes_lock = threading.Lock()

    def worker(idx: int) -> None:
        ev = EvidenceRecord(
            evidence_id=f"ev-race-{idx}",
            evidence_type=EvidenceType.CONVERSATION,
            content=f"Concurrent update {idx}.",
        )
        upd = MemoryUpdate(
            update_id=f"upd-race-{idx}",
            operation=UpdateOperation.REPLACE,
            target_memory_id="memory-001",
            proposed_memory=MemoryPayload(
                subject="Customer",
                predicate="billing_preference",
                value=f"Option-{idx}",
                scope="General preference",
            ),
            evidence_ids=[f"ev-race-{idx}"],
        )
        try:
            barrier.wait(timeout=30)
            result = repo.apply_batch_updates(
                "agent-001",
                request_id=f"req-race-{idx}",
                idempotency_key=f"idem-race-{idx}",
                expected_memory_version="v1",
                new_version=f"v2-{idx}",
                evidence=[ev],
                updates=[upd],
            )
            with outcomes_lock:
                outcomes.append(("ok", result, None))
        except Exception as exc:
            barrier.abort()
            with outcomes_lock:
                outcomes.append(("err", exc, traceback.format_exc()))

    t1 = threading.Thread(target=worker, args=(1,), name="repo-race-1")
    t2 = threading.Thread(target=worker, args=(2,), name="repo-race-2")
    t1.start()
    t2.start()
    try:
        t1.join(timeout=60)
        t2.join(timeout=60)
    finally:
        # Ensure neither thread is left holding DB locks into the next test's TRUNCATE.
        for thread in (t1, t2):
            if thread.is_alive():
                thread.join(timeout=30)

    alive = [t.name for t in (t1, t2) if t.is_alive()]
    assert not alive, f"Concurrent worker thread(s) did not finish before timeout: {alive}"

    successes = [val for kind, val, _ in outcomes if kind == "ok"]
    errors = [(val, tb) for kind, val, tb in outcomes if kind == "err"]
    error_report = "\n".join(
        f"{type(exc).__name__}: {exc}\n{tb}" for exc, tb in errors
    )

    assert len(successes) == 1, (
        f"Expected exactly 1 commit, got {len(successes)} successes and "
        f"{len(errors)} errors.\n{error_report}"
    )
    assert len(errors) == 1, (
        f"Expected exactly 1 rejection, got {len(errors)} errors.\n{error_report}"
    )
    assert isinstance(errors[0][0], StaleVersionError), (
        f"Expected StaleVersionError, got {type(errors[0][0]).__name__}:\n{error_report}"
    )
    assert repo.get_agent("agent-001").current_memory_version == successes[0].resulting_memory_version


def test_duplicate_request_prevention_per_agent(repo: MemoryRepository):
    _seed_agent_with_v1(repo, "agent-a", "memory-001")
    _seed_agent_with_v1(repo, "agent-b", "memory-001")

    def make_request(agent_id: str, req_id: str) -> VerificationRequest:
        ev = EvidenceRecord(
            evidence_id="ev-dup",
            evidence_type=EvidenceType.CONVERSATION,
            content="Update billing preference.",
        )
        mem = MemoryRecord(
            memory_id="memory-001",
            subject="Customer",
            predicate="billing_preference",
            value="Monthly billing",
            scope="General preference",
            evidence_ids=("ev-dup",),
        )
        upd = MemoryUpdate(
            update_id="upd-dup",
            operation=UpdateOperation.REPLACE,
            target_memory_id="memory-001",
            proposed_memory=MemoryPayload(
                subject="Customer",
                predicate="billing_preference",
                value="Quarterly billing",
                scope="General preference",
            ),
            evidence_ids=["ev-dup"],
        )
        return VerificationRequest(
            request_id=req_id,
            idempotency_key="shared-key",
            agent_id=agent_id,
            expected_memory_version="v1",
            context_manifest=ContextManifest(
                snapshot_id="snap-1",
                memory_version="v1",
                scope_description="Billing",
                included_memory_ids=("memory-001",),
                completeness=ContextCompleteness.COMPLETE,
            ),
            current_memories=(mem,),
            evidence=(ev,),
            updates=(upd,),
        )

    first = repo.apply_update_request(make_request("agent-a", "req-a1"), new_version="v2")
    # Same idempotency key on a DIFFERENT agent succeeds.
    second_agent = repo.apply_update_request(make_request("agent-b", "req-b1"), new_version="v2")
    assert first.request_id != second_agent.request_id

    # Same idempotency key on the SAME agent is rejected without mutating state.
    with pytest.raises(DuplicateRequestError) as exc_info:
        repo.apply_update_request(make_request("agent-a", "req-a2"), new_version="v3")

    assert exc_info.value.existing_request_id == first.request_id
    assert exc_info.value.existing_resulting_version == "v2"
    assert repo.get_agent("agent-a").current_memory_version == "v2"


def test_audit_event_creation(repo: MemoryRepository):
    _seed_agent_with_v1(repo, "agent-001", "memory-001")
    ev = EvidenceRecord(
        evidence_id="ev-audit",
        evidence_type=EvidenceType.TOOL_OUTPUT,
        content="Verified billing update.",
    )
    result = repo.apply_batch_updates(
        "agent-001",
        request_id="req-audit",
        idempotency_key="idem-audit",
        expected_memory_version="v1",
        new_version="v2",
        evidence=[ev],
        updates=[
            MemoryUpdate(
                update_id="upd-audit",
                operation=UpdateOperation.REPLACE,
                target_memory_id="memory-001",
                proposed_memory=MemoryPayload(
                    subject="Customer",
                    predicate="billing_preference",
                    value="Quarterly billing",
                    scope="General preference",
                ),
                evidence_ids=["ev-audit"],
            )
        ],
    )

    events = repo.get_audit_events("agent-001", request_id="req-audit")
    assert len(events) == 1
    event = events[0]
    assert event.event_id == result.audit_event_id
    assert event.request_id == result.request_id
    assert event.event_type == "update_request.committed"
    assert event.details["idempotency_key"] == "idem-audit"
    assert event.details["expected_memory_version"] == "v1"
    assert event.details["resulting_memory_version"] == "v2"
    assert event.details["snapshot_id"] == str(result.snapshot_id)
    assert len(event.details["operations"]) == 1
    assert len(event.details["created_revision_ids"]) == 1
