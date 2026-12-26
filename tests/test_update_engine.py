import pytest
from pydantic import ValidationError

from gated_sleep.models import (
    MemoryPayload,
    MemoryUpdate,
    MemoryStatus,
    UpdateOperation,
    MemoryRecord
)

from gated_sleep.state import MemorySnapshot
from gated_sleep.update_engine import (
    MemoryUpdateError,
    apply_update,
    apply_updates,
)


@pytest.fixture
def initial_snapshot():
    memory = MemoryRecord(
        memory_id="memory-001",
        subject="Customer",
        predicate="billing_preference",
        value="Monthly billing",
        scope="General preference",
        evidence_ids=["evidence-old"],
    )

    return MemorySnapshot(
        version="v1",
        memories=(memory,),
    )


def test_create_adds_new_memory(initial_snapshot):
    update = MemoryUpdate(
        update_id="update-001",
        operation=UpdateOperation.CREATE,
        new_memory_id="memory-002",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="payment_method",
            value="Bank transfer",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    result = apply_update(
        initial_snapshot,
        update,
        {"evidence-new"},
        "v2",
        expected_version="v1",
    )

    assert len(result.memories) == 2
    assert result.get_memory("memory-002") is not None


def test_replace_preserves_memory_id(initial_snapshot):
    update = MemoryUpdate(
        update_id="update-002",
        operation=UpdateOperation.REPLACE,
        target_memory_id="memory-001",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="billing_preference",
            value="Quarterly billing",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    result = apply_update(
        initial_snapshot,
        update,
        {"evidence-new"},
        "v2",
        expected_version="v1",
    )

    memory = result.get_memory("memory-001")

    assert memory.value == "Quarterly billing"
    assert memory.status == MemoryStatus.ACTIVE


def test_supersede_preserves_old_memory(initial_snapshot):
    update = MemoryUpdate(
        update_id="update-003",
        operation=UpdateOperation.SUPERSEDE,
        target_memory_id="memory-001",
        new_memory_id="memory-002",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="billing_preference",
            value="Quarterly billing",
            scope="New contract",
        ),
        evidence_ids=["evidence-new"],
    )

    result = apply_update(
        initial_snapshot,
        update,
        {"evidence-new"},
        "v2",
        expected_version="v1",
    )

    old_memory = result.get_memory("memory-001")
    new_memory = result.get_memory("memory-002")

    assert old_memory.status == MemoryStatus.SUPERSEDED
    assert new_memory.value == "Quarterly billing"
    assert new_memory.supersedes_memory_id == "memory-001"


def test_archive_changes_status(initial_snapshot):
    update = MemoryUpdate(
        update_id="update-004",
        operation=UpdateOperation.ARCHIVE,
        target_memory_id="memory-001",
        evidence_ids=["evidence-new"],
    )

    result = apply_update(
        initial_snapshot,
        update,
        {"evidence-new"},
        "v2",
        expected_version="v1",
    )

    assert (
        result.get_memory("memory-001").status
        == MemoryStatus.ARCHIVED
    )


def test_original_snapshot_is_unchanged(initial_snapshot):
    update = MemoryUpdate(
        update_id="update-005",
        operation=UpdateOperation.ARCHIVE,
        target_memory_id="memory-001",
        evidence_ids=["evidence-new"],
    )

    apply_update(
        initial_snapshot,
        update,
        {"evidence-new"},
        "v2",
        expected_version="v1",
    )

    assert initial_snapshot.version == "v1"
    assert (
        initial_snapshot.get_memory("memory-001").status
        == MemoryStatus.ACTIVE
    )


def test_missing_evidence_rejects_update(initial_snapshot):
    update = MemoryUpdate(
        update_id="update-006",
        operation=UpdateOperation.ARCHIVE,
        target_memory_id="memory-001",
        evidence_ids=["missing-evidence"],
    )

    with pytest.raises(MemoryUpdateError):
        apply_update(
            initial_snapshot,
            update,
            set(),
            "v2",
            expected_version="v1",
        )


def test_duplicate_memory_id_is_rejected(initial_snapshot):
    update = MemoryUpdate(
        update_id="update-007",
        operation=UpdateOperation.CREATE,
        new_memory_id="memory-001",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="payment_method",
            value="Bank transfer",
            scope="General",
        ),
        evidence_ids=["evidence-new"],
    )

    with pytest.raises(MemoryUpdateError):
        apply_update(
            initial_snapshot,
            update,
            {"evidence-new"},
            "v2",
            expected_version="v1",
        )


def test_cannot_update_archived_memory(initial_snapshot):
    archive_update = MemoryUpdate(
        update_id="update-008",
        operation=UpdateOperation.ARCHIVE,
        target_memory_id="memory-001",
        evidence_ids=["evidence-new"],
    )

    archived_snapshot = apply_update(
        initial_snapshot,
        archive_update,
        {"evidence-new"},
        "v2",
        expected_version="v1",
    )

    replace_update = MemoryUpdate(
        update_id="update-009",
        operation=UpdateOperation.REPLACE,
        target_memory_id="memory-001",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="billing_preference",
            value="Quarterly billing",
            scope="General",
        ),
        evidence_ids=["evidence-new"],
    )

    with pytest.raises(MemoryUpdateError):
        apply_update(
            archived_snapshot,
            replace_update,
            {"evidence-new"},
            "v3",
            expected_version="v2",
        )


def test_snapshot_memory_cannot_be_modified(initial_snapshot):
    memory = initial_snapshot.memories[0]

    with pytest.raises(ValidationError):
        memory.value = "Modified value"


def test_snapshot_evidence_ids_are_immutable(initial_snapshot):
    memory = initial_snapshot.memories[0]

    assert isinstance(memory.evidence_ids, tuple)

    with pytest.raises(AttributeError):
        memory.evidence_ids.append("new-evidence")


def test_snapshot_memory_collection_is_immutable(initial_snapshot):
    assert isinstance(initial_snapshot.memories, tuple)

    with pytest.raises(AttributeError):
        initial_snapshot.memories.append(initial_snapshot.memories[0])


def test_replace_preserves_created_at(initial_snapshot):
    original = initial_snapshot.get_memory("memory-001")

    update = MemoryUpdate(
        update_id="update-replace-timestamp",
        operation=UpdateOperation.REPLACE,
        target_memory_id="memory-001",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="billing_preference",
            value="Quarterly billing",
            scope="General preference",
        ),
        evidence_ids=["evidence-001"],
    )

    updated = apply_update(
        initial_snapshot,
        update,
        {"evidence-001"},
        "v2",
        expected_version="v1",
    )

    replacement = updated.get_memory("memory-001")

    assert replacement.created_at == original.created_at
    assert replacement.updated_at >= original.updated_at


def test_archive_updates_updated_at(initial_snapshot):
    original = initial_snapshot.get_memory("memory-001")

    update = MemoryUpdate(
        update_id="update-archive-timestamp",
        operation=UpdateOperation.ARCHIVE,
        target_memory_id="memory-001",
        evidence_ids=["evidence-001"],
    )

    updated = apply_update(
        initial_snapshot,
        update,
        {"evidence-001"},
        "v2",
        expected_version="v1",
    )

    archived = updated.get_memory("memory-001")

    assert archived.status == MemoryStatus.ARCHIVED
    assert archived.updated_at >= original.updated_at


def test_batch_commits_all_updates(initial_snapshot):
    second_memory = MemoryRecord(
        memory_id="memory-002",
        subject="Customer",
        predicate="notification_preference",
        value="Email",
        scope="General preference",
        evidence_ids=("evidence-old",),
    )

    snapshot = MemorySnapshot(
        version="v1",
        memories=initial_snapshot.memories + (second_memory,),
    )

    create_update = MemoryUpdate(
        update_id="batch-create",
        operation=UpdateOperation.CREATE,
        new_memory_id="memory-003",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="payment_method",
            value="Bank transfer",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    replace_update = MemoryUpdate(
        update_id="batch-replace",
        operation=UpdateOperation.REPLACE,
        target_memory_id="memory-001",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="billing_preference",
            value="Quarterly billing",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    archive_update = MemoryUpdate(
        update_id="batch-archive",
        operation=UpdateOperation.ARCHIVE,
        target_memory_id="memory-002",
        evidence_ids=["evidence-new"],
    )

    result = apply_updates(
        snapshot,
        [create_update, replace_update, archive_update],
        {"evidence-new"},
        "v2",
        expected_version="v1",
    )

    assert result.version == "v2"
    assert result.get_memory("memory-003") is not None
    assert result.get_memory("memory-001").value == "Quarterly billing"
    assert result.get_memory("memory-002").status == MemoryStatus.ARCHIVED


def test_batch_failure_does_not_change_original_snapshot(initial_snapshot):
    valid_update = MemoryUpdate(
        update_id="batch-valid",
        operation=UpdateOperation.CREATE,
        new_memory_id="memory-002",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="payment_method",
            value="Bank transfer",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    invalid_update = MemoryUpdate(
        update_id="batch-invalid",
        operation=UpdateOperation.REPLACE,
        target_memory_id="missing-memory",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="billing_preference",
            value="Quarterly billing",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    with pytest.raises(MemoryUpdateError):
        apply_updates(
            initial_snapshot,
            [valid_update, invalid_update],
            {"evidence-new"},
            "v2",
            expected_version="v1",
        )

    assert initial_snapshot.version == "v1"
    assert len(initial_snapshot.memories) == 1
    assert initial_snapshot.get_memory("memory-002") is None


def test_batch_rejects_duplicate_targets(initial_snapshot):
    first_update = MemoryUpdate(
        update_id="batch-replace",
        operation=UpdateOperation.REPLACE,
        target_memory_id="memory-001",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="billing_preference",
            value="Quarterly billing",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    second_update = MemoryUpdate(
        update_id="batch-archive",
        operation=UpdateOperation.ARCHIVE,
        target_memory_id="memory-001",
        evidence_ids=["evidence-new"],
    )

    with pytest.raises(MemoryUpdateError, match="same memory"):
        apply_updates(
            initial_snapshot,
            [first_update, second_update],
            {"evidence-new"},
            "v2",
            expected_version="v1",
        )


def test_batch_rejects_duplicate_update_ids(initial_snapshot):
    update = MemoryUpdate(
        update_id="duplicate-id",
        operation=UpdateOperation.CREATE,
        new_memory_id="memory-002",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="payment_method",
            value="Bank transfer",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    with pytest.raises(MemoryUpdateError, match="Duplicate update IDs"):
        apply_updates(
            initial_snapshot,
            [update, update],
            {"evidence-new"},
            "v2",
            expected_version="v1",
        )

def test_batch_accepts_current_version(initial_snapshot):
    update = MemoryUpdate(
        update_id="concurrency-001",
        operation=UpdateOperation.CREATE,
        new_memory_id="memory-002",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="payment_method",
            value="Bank transfer",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    result = apply_updates(
        initial_snapshot,
        [update],
        {"evidence-new"},
        "v2",
        expected_version="v1",
    )

    assert result.version == "v2"


def test_batch_rejects_stale_version(initial_snapshot):
    update = MemoryUpdate(
        update_id="concurrency-002",
        operation=UpdateOperation.CREATE,
        new_memory_id="memory-002",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="payment_method",
            value="Bank transfer",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    with pytest.raises(MemoryUpdateError, match="Stale memory version"):
        apply_updates(
            initial_snapshot,
            [update],
            {"evidence-new"},
            "v3",
            expected_version="v0",
        )


def test_stale_update_does_not_change_snapshot(initial_snapshot):
    update = MemoryUpdate(
        update_id="concurrency-003",
        operation=UpdateOperation.CREATE,
        new_memory_id="memory-002",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="payment_method",
            value="Bank transfer",
            scope="General preference",
        ),
        evidence_ids=["evidence-new"],
    )

    with pytest.raises(MemoryUpdateError):
        apply_update(
            initial_snapshot,
            update,
            {"evidence-new"},
            "v2",
            expected_version="v0",
        )

    assert initial_snapshot.version == "v1"
    assert len(initial_snapshot.memories) == 1