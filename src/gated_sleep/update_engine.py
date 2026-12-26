
from datetime import datetime, timezone

from gated_sleep.models import (
    MemoryRecord,
    MemoryStatus,
    MemoryUpdate,
    UpdateOperation,
)
from gated_sleep.state import MemorySnapshot


class MemoryUpdateError(Exception):
    """Raised when a memory update cannot be applied."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_memory(
    update: MemoryUpdate,
    memory_id: str,
) -> MemoryRecord:
    if update.proposed_memory is None:
        raise MemoryUpdateError(
            "A proposed memory is required."
        )

    timestamp = utc_now()

    return MemoryRecord(
        memory_id=memory_id,
        **update.proposed_memory.model_dump(),
        evidence_ids=update.evidence_ids,
        created_at=timestamp,
        updated_at=timestamp,
    )


def _apply_single_update(
    memories: list[MemoryRecord],
    update: MemoryUpdate,
    available_evidence_ids: set[str],
) -> None:
    """Apply one update to a temporary working collection."""

    missing_evidence = (
        set(update.evidence_ids) - available_evidence_ids
    )

    if missing_evidence:
        raise MemoryUpdateError(
            f"Missing evidence: {sorted(missing_evidence)}"
        )

    if update.operation == UpdateOperation.CREATE:
        new_id = update.new_memory_id

        if not new_id:
            raise MemoryUpdateError(
                "CREATE requires new_memory_id."
            )

        if any(memory.memory_id == new_id for memory in memories):
            raise MemoryUpdateError(
                f"Memory ID already exists: {new_id}"
            )

        memories.append(create_memory(update, new_id))
        return

    target_id = update.target_memory_id

    target_index = next(
        (
            index
            for index, memory in enumerate(memories)
            if memory.memory_id == target_id
        ),
        None,
    )

    if target_index is None:
        raise MemoryUpdateError(
            "Target memory does not exist."
        )

    target = memories[target_index]

    if target.status != MemoryStatus.ACTIVE:
        raise MemoryUpdateError(
            "Only active memories can be updated."
        )

    if update.operation == UpdateOperation.REPLACE:
        if update.proposed_memory is None:
            raise MemoryUpdateError(
                "REPLACE requires proposed_memory."
            )

        memories[target_index] = MemoryRecord(
            memory_id=target.memory_id,
            **update.proposed_memory.model_dump(),
            evidence_ids=update.evidence_ids,
            created_at=target.created_at,
            updated_at=utc_now(),
        )

    elif update.operation == UpdateOperation.SUPERSEDE:
        new_id = update.new_memory_id

        if not new_id:
            raise MemoryUpdateError(
                "SUPERSEDE requires new_memory_id."
            )

        if any(memory.memory_id == new_id for memory in memories):
            raise MemoryUpdateError(
                f"Memory ID already exists: {new_id}"
            )

        memories[target_index] = MemoryRecord(
            **{
                **target.model_dump(),
                "status": MemoryStatus.SUPERSEDED,
                "updated_at": utc_now(),
            }
        )

        successor = create_memory(update, new_id)

        successor = MemoryRecord(
            **{
                **successor.model_dump(),
                "supersedes_memory_id": target.memory_id,
            }
        )

        memories.append(successor)

    elif update.operation == UpdateOperation.ARCHIVE:
        memories[target_index] = MemoryRecord(
            **{
                **target.model_dump(),
                "status": MemoryStatus.ARCHIVED,
                "updated_at": utc_now(),
            }
        )

    else:
        raise MemoryUpdateError(
            f"Unsupported update operation: {update.operation}"
        )


def apply_updates(
    snapshot: MemorySnapshot,
    updates: tuple[MemoryUpdate, ...] | list[MemoryUpdate],
    available_evidence_ids: set[str],
    new_version: str,
    *,
    expected_version: str,
) -> MemorySnapshot:
    """
    Apply multiple memory updates atomically.

    Returns a new snapshot only if every update succeeds.
    The original snapshot remains unchanged.
    """

    if expected_version != snapshot.version:
        raise MemoryUpdateError(
            f"Stale memory version. "
            f"Expected {expected_version}, "
            f"but current version is {snapshot.version}."
        )

    if not new_version or not new_version.strip():
        raise MemoryUpdateError(
            "New snapshot version cannot be empty."
        )

    if new_version == snapshot.version:
        raise MemoryUpdateError(
            "New snapshot version must differ from current version."
        )

    if not updates:
        raise MemoryUpdateError(
            "At least one update is required."
        )

    # Prevent duplicate update identifiers.
    update_ids = [update.update_id for update in updates]

    if len(update_ids) != len(set(update_ids)):
        raise MemoryUpdateError(
            "Duplicate update IDs are not allowed."
        )

    # One operation per existing target in a batch.
    target_ids = [
        update.target_memory_id
        for update in updates
        if update.target_memory_id is not None
    ]

    if len(target_ids) != len(set(target_ids)):
        raise MemoryUpdateError(
            "Multiple updates targeting the same memory "
            "are not allowed in one batch."
        )

    # Work on a separate collection.
    working_memories = list(snapshot.memories)

    for update in updates:
        _apply_single_update(
            working_memories,
            update,
            available_evidence_ids,
        )

    # Construct the new snapshot only after all updates succeed.
    return MemorySnapshot(
        version=new_version,
        memories=tuple(working_memories),
    )


def apply_update(
    snapshot: MemorySnapshot,
    update: MemoryUpdate,
    available_evidence_ids: set[str],
    new_version: str,
    *,
    expected_version: str,
) -> MemorySnapshot:
    """Apply one memory update using the batch transaction engine."""

    return apply_updates(
        snapshot=snapshot,
        updates=(update,),
        available_evidence_ids=available_evidence_ids,
        new_version=new_version,
        expected_version=expected_version,
    )
