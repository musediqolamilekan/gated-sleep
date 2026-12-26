
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        frozen=True,
    )


class MemoryStatus(str, Enum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    ARCHIVED = "archived"


class EvidenceType(str, Enum):
    CONVERSATION = "conversation"
    DOCUMENT = "document"
    TOOL_OUTPUT = "tool_output"
    EXTERNAL_SOURCE = "external_source"


class UpdateOperation(str, Enum):
    CREATE = "create"
    REPLACE = "replace"
    SUPERSEDE = "supersede"
    ARCHIVE = "archive"


class ContextCompleteness(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


class AdmissionDecision(str, Enum):
    COMMIT = "commit"
    REJECT = "reject"
    QUARANTINE = "quarantine"


class MemoryPayload(StrictModel):
    subject: str = Field(min_length=1)
    predicate: str = Field(min_length=1)
    value: str = Field(min_length=1)
    scope: str = Field(min_length=1)

    valid_from: Optional[datetime] = None
    valid_until: Optional[datetime] = None

    @model_validator(mode="after")
    def validate_validity_period(self):
        if (
            self.valid_from is not None
            and self.valid_until is not None
            and self.valid_until <= self.valid_from
        ):
            raise ValueError(
                "valid_until must be later than valid_from"
            )
        return self


class MemoryRecord(MemoryPayload):
    memory_id: str = Field(min_length=1)
    status: MemoryStatus = MemoryStatus.ACTIVE
    evidence_ids: tuple[str, ...] = ()
    created_at: datetime = Field(default_factory=utc_now)
    supersedes_memory_id: Optional[str] = None
    updated_at: datetime = Field(default_factory=utc_now)


class EvidenceRecord(StrictModel):
    evidence_id: str = Field(min_length=1)
    evidence_type: EvidenceType
    content: str = Field(min_length=1)
    source_reference: Optional[str] = None
    observed_at: datetime = Field(default_factory=utc_now)


class MemoryUpdate(StrictModel):
    update_id: str = Field(min_length=1)
    operation: UpdateOperation
    target_memory_id: Optional[str] = None
    proposed_memory: Optional[MemoryPayload] = None
    evidence_ids: list[str] = Field(min_length=1)
    rationale: Optional[str] = None
    new_memory_id: Optional[str] = None

    @model_validator(mode="after")
    def validate_operation(self):
        if self.operation == UpdateOperation.CREATE:
            if self.target_memory_id is not None:
                raise ValueError(
                    "CREATE cannot have a target memory"
                )
            if self.proposed_memory is None:
                raise ValueError(
                    "CREATE requires proposed_memory"
                )
            if not self.new_memory_id:
                raise ValueError(
                    "CREATE requires new_memory_id"
                )

        elif self.operation == UpdateOperation.REPLACE:
            if not self.target_memory_id:
                raise ValueError(
                    "REPLACE requires target_memory_id"
                )
            if self.proposed_memory is None:
                raise ValueError(
                    "REPLACE requires proposed_memory"
                )
            if self.new_memory_id is not None:
                raise ValueError(
                    "REPLACE retains the existing memory ID"
                )

        elif self.operation == UpdateOperation.SUPERSEDE:
            if not self.target_memory_id:
                raise ValueError(
                    "SUPERSEDE requires target_memory_id"
                )
            if self.proposed_memory is None:
                raise ValueError(
                    "SUPERSEDE requires proposed_memory"
                )
            if not self.new_memory_id:
                raise ValueError(
                    "SUPERSEDE requires new_memory_id"
                )

        elif self.operation == UpdateOperation.ARCHIVE:
            if not self.target_memory_id:
                raise ValueError(
                    "ARCHIVE requires target_memory_id"
                )
            if self.proposed_memory is not None:
                raise ValueError(
                    "ARCHIVE cannot have proposed_memory"
                )
            if self.new_memory_id is not None:
                raise ValueError(
                    "ARCHIVE cannot have new_memory_id"
                )

        return self


class ContextManifest(StrictModel):
    snapshot_id: str = Field(min_length=1)
    memory_version: str = Field(min_length=1)
    scope_description: str = Field(min_length=1)
    included_memory_ids: tuple[str, ...]
    completeness: ContextCompleteness
    omitted_memory_count: int = Field(default=0, ge=0)


class VerificationRequest(StrictModel):
    request_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    expected_memory_version: str = Field(min_length=1)

    context_manifest: ContextManifest
    current_memories: tuple[MemoryRecord, ...]
    evidence: tuple[EvidenceRecord, ...]
    updates: tuple[MemoryUpdate, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_request_references(self):
        memory_ids = {
            memory.memory_id for memory in self.current_memories
        }
        manifest_ids = set(
            self.context_manifest.included_memory_ids
        )
        evidence_ids = {
            item.evidence_id for item in self.evidence
        }

        if self.expected_memory_version != self.context_manifest.memory_version:
            raise ValueError("Memory version does not match context manifest")

        if memory_ids != manifest_ids:
            raise ValueError(
                "Supplied memories do not match manifest memory IDs"
            )

        for update in self.updates:
            if update.target_memory_id and update.target_memory_id not in memory_ids:
                raise ValueError(
                    f"Target memory not supplied: {update.target_memory_id}"
                )

            missing_evidence = set(update.evidence_ids) - evidence_ids
            if missing_evidence:
                raise ValueError(
                    f"Missing evidence references: {sorted(missing_evidence)}"
                )

        return self


class CheckResult(StrictModel):
    check_name: str
    passed: bool
    explanation: str


class VerificationResult(StrictModel):
    request_id: str
    decision: AdmissionDecision
    checks: tuple[CheckResult, ...]
    reasons: tuple[str, ...]
    checked_at: datetime = Field(default_factory=utc_now)
    verified_memory_version: str
