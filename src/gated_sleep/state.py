from pydantic import Field, model_validator

from gated_sleep.models import MemoryRecord, StrictModel


class MemorySnapshot(StrictModel):
    version: str = Field(min_length=1)
    memories: tuple[MemoryRecord, ...]

    @model_validator(mode="after")
    def validate_unique_memory_ids(self):
        memory_ids = [
            memory.memory_id for memory in self.memories
        ]

        if len(memory_ids) != len(set(memory_ids)):
            raise ValueError("Memory IDs must be unique")

        return self

    def get_memory(self, memory_id: str) -> MemoryRecord | None:
        return next(
            (
                memory
                for memory in self.memories
                if memory.memory_id == memory_id
            ),
            None,
        )