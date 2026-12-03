"""Task domain models and mutation result contracts."""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from utils.time_parser import parse_time, validate_duration_minutes


class TaskStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    AWAITING_FEEDBACK = "awaiting_feedback"
    COMPLETED = "completed"
    PARTIALLY_COMPLETED = "partially_completed"
    INCOMPLETE = "incomplete"


class DraftImpact(str, Enum):
    UNCHANGED = "unchanged"
    INVALIDATED = "invalidated"
    REGENERATED = "regenerated"


class TaskCreate(BaseModel):
    model_config = ConfigDict(
        str_strip_whitespace=True,
        extra="forbid",
    )

    name: str = Field(min_length=1, max_length=200)
    duration_minutes: int = Field(gt=0, le=1440)
    task_date: date
    preferred_start_time: time | None = None

    @field_validator("duration_minutes", mode="before")
    @classmethod
    def _validate_duration(cls, value: Any) -> int:
        return validate_duration_minutes(value)

    @field_validator("preferred_start_time", mode="before")
    @classmethod
    def _validate_preferred_time(cls, value: Any) -> time | None:
        if value is None or value == "":
            return None
        return parse_time(value)


class Task(TaskCreate):
    id: str = Field(default_factory=lambda: str(uuid4()))
    status: TaskStatus = TaskStatus.PENDING
    feedback: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TaskMutationResult(BaseModel):
    """Structured outcome returned by TaskService write operations."""

    model_config = ConfigDict(extra="forbid")

    task: Task | None = None
    tasks: list[Task] = Field(default_factory=list)
    deleted_task_id: str | None = None
    deleted_task_name: str | None = None
    changed: bool = True
    draft_impact: DraftImpact = DraftImpact.UNCHANGED
    new_schedule_id: str | None = None
    message: str = ""
