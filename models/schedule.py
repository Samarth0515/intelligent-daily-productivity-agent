
from datetime import date, time, datetime, timezone
from enum import Enum
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator


class ScheduleStatus(str, Enum):
    DRAFT = "draft"
    CONFIRMED = "confirmed"
    ENDED = "ended"


class PreferredSlot(BaseModel):

    task_id: str
    start_time: time


class ScheduleRequest(BaseModel):

    start_time: time
    end_time: time

    preferred_slots: list[PreferredSlot] = Field(
        default_factory=list
    )

    
    @model_validator(mode="after")
    def validate_time_window(self):

        # 1. Collect all time values

        times = [
            self.start_time,
            self.end_time,
            *[
                slot.start_time
                for slot in self.preferred_slots
            ]
        ]

        # 2. Validate precision and timezone

        for value in times:

            if (
                value.second
                or value.microsecond
                or value.tzinfo is not None
            ):
                raise ValueError(
                    "Use local time with minute precision."
                )

        # 3. Validate available time window

        if self.start_time >= self.end_time:

            raise ValueError(
                "End time must be after start time."
            )

        # 4. Validate duplicate preferences

        task_ids = [
            slot.task_id
            for slot in self.preferred_slots
        ]

        if len(task_ids) != len(set(task_ids)):

            raise ValueError(
                "A task cannot have multiple preferred slots."
            )

        # 5. Return validated model

        return self



class ScheduledTask(BaseModel):

    task_id: str
    task_name: str

    start_time: time
    end_time: time

    duration_minutes: int = Field(gt=0)

    is_preferred: bool = False


class Schedule(BaseModel):

    id: str = Field(
        default_factory=lambda: str(uuid4())
    )

    schedule_date: date

    start_time: time
    end_time: time

    status: ScheduleStatus = ScheduleStatus.DRAFT

    preferred_slots: list[PreferredSlot] = Field(
        default_factory=list
    )

    tasks: list[ScheduledTask] = Field(
        default_factory=list
    )

    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    confirmed_at: datetime | None = None
