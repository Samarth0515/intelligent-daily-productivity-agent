from datetime import date, datetime, timezone
from enum import Enum
from uuid import uuid4

from pydantic import BaseModel, Field, ConfigDict


class TaskStatus(str, Enum):

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    AWAITING_FEEDBACK = "awaiting_feedback"
    COMPLETED = "completed"
    PARTIALLY_COMPLETED = "partially_completed"
    INCOMPLETE = "incomplete"


class TaskCreate(BaseModel):

    model_config = ConfigDict(
        str_strip_whitespace=True,
        extra="forbid"
    )

    name: str = Field(
        min_length=1,
        mix_length=200
    )

    duration_minutes: int = Field(
        gt=0,
        le=1440
    )

    task_date : date


class Task(TaskCreate):

    id: str = Field(
        default_factory=lambda: str(uuid4())
    )

    status: TaskStatus = TaskStatus.PENDING

    feedback : str | None = None

    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    