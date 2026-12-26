
import pytest
from pydantic import ValidationError

from gated_sleep.models import (
    AdmissionDecision,
    ContextCompleteness,
    ContextManifest,
    EvidenceRecord,
    EvidenceType,
    MemoryPayload,
    MemoryRecord,
    MemoryUpdate,
    UpdateOperation,
    VerificationRequest,
)


def build_valid_request():
    evidence = EvidenceRecord(
        evidence_id="evidence-001",
        evidence_type=EvidenceType.CONVERSATION,
        content="The customer requested quarterly billing.",
    )

    memory = MemoryRecord(
        memory_id="memory-001",
        subject="Customer",
        predicate="billing_preference",
        value="Monthly billing",
        scope="General preference",
        evidence_ids=["evidence-001"],
    )

    update = MemoryUpdate(
        update_id="update-001",
        operation=UpdateOperation.SUPERSEDE,
        target_memory_id="memory-001",
        new_memory_id="memory-002",
        proposed_memory=MemoryPayload(
            subject="Customer",
            predicate="billing_preference",
            value="Quarterly billing",
            scope="New contract",
        ),
        evidence_ids=["evidence-001"],
    )

    manifest = ContextManifest(
        snapshot_id="snapshot-001",
        memory_version="v1",
        scope_description="Customer billing memories",
        included_memory_ids=["memory-001"],
        completeness=ContextCompleteness.COMPLETE,
    )

    return VerificationRequest(
        request_id="request-001",
        idempotency_key="key-001",
        agent_id="agent-001",
        expected_memory_version="v1",
        context_manifest=manifest,
        current_memories=[memory],
        evidence=[evidence],
        updates=[update],
    )


def test_valid_request_is_created():
    request = build_valid_request()

    assert request.agent_id == "agent-001"
    assert request.updates[0].operation == UpdateOperation.SUPERSEDE


def test_create_cannot_have_target_memory():
    with pytest.raises(ValidationError):
        MemoryUpdate(
            update_id="update-002",
            operation=UpdateOperation.CREATE,
            target_memory_id="memory-001",
            proposed_memory=MemoryPayload(
                subject="Customer",
                predicate="billing",
                value="Quarterly",
                scope="General",
            ),
            evidence_ids=["evidence-001"],
        )


def test_replace_requires_target_memory():
    with pytest.raises(ValidationError):
        MemoryUpdate(
            update_id="update-003",
            operation=UpdateOperation.REPLACE,
            proposed_memory=MemoryPayload(
                subject="Customer",
                predicate="billing",
                value="Quarterly",
                scope="General",
            ),
            evidence_ids=["evidence-001"],
        )


def test_request_rejects_missing_evidence():
    request = build_valid_request()
    data = request.model_dump()

    data["updates"][0]["evidence_ids"] = ["missing-evidence"]

    with pytest.raises(ValidationError):
        VerificationRequest.model_validate(data)


def test_request_rejects_version_mismatch():
    request = build_valid_request()

    with pytest.raises(ValidationError):
        VerificationRequest(
            **{
                **request.model_dump(),
                "expected_memory_version": "v2",
            }
        )
