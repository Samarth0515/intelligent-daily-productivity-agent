"""Schedule domain models and planning-day window model."""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from utils.time_parser import parse_time, validate_duration_minutes


class ScheduleStatus(str, Enum):
    DRAFT = "draft"
    CONFIRMED = "confirmed"
    ENDED = "ended"


def _ensure_minute_time(value: Any) -> time:
    return parse_time(value)


class PreferredSlot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    start_time: time

    @field_validator("start_time", mode="before")
    @classmethod
    def _parse_start(cls, value: Any) -> time:
        return _ensure_minute_time(value)


class ScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_time: time
    end_time: time
    preferred_slots: list[PreferredSlot] = Field(default_factory=list)

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def _parse_endpoints(cls, value: Any) -> time:
        return _ensure_minute_time(value)

    @model_validator(mode="after")
    def validate_time_window(self) -> ScheduleRequest:
        if self.start_time >= self.end_time:
            raise ValueError("End time must be after start time.")

        task_ids = [slot.task_id for slot in self.preferred_slots]
        if len(task_ids) != len(set(task_ids)):
            raise ValueError("A task cannot have multiple preferred slots.")

        return self


class ScheduledTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    task_name: str = Field(min_length=1, max_length=200)
    start_time: time
    end_time: time
    duration_minutes: int = Field(gt=0, le=1440)
    is_preferred: bool = False

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def _parse_times(cls, value: Any) -> time:
        return _ensure_minute_time(value)

    @field_validator("duration_minutes", mode="before")
    @classmethod
    def _validate_duration(cls, value: Any) -> int:
        return validate_duration_minutes(value)

    @model_validator(mode="after")
    def validate_interval(self) -> ScheduledTask:
        start_mins = self.start_time.hour * 60 + self.start_time.minute
        end_mins = self.end_time.hour * 60 + self.end_time.minute
        if start_mins >= end_mins:
            raise ValueError("Scheduled task end_time must be after start_time.")
        if (end_mins - start_mins) != self.duration_minutes:
            raise ValueError(
                "Scheduled task interval length must equal duration_minutes."
            )
        return self


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()))
    schedule_date: date
    start_time: time
    end_time: time
    status: ScheduleStatus = ScheduleStatus.DRAFT
    preferred_slots: list[PreferredSlot] = Field(default_factory=list)
    tasks: list[ScheduledTask] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    confirmed_at: datetime | None = None
    legacy_unverified: bool = False

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def _parse_bounds(cls, value: Any) -> time:
        return _ensure_minute_time(value)

    @model_validator(mode="after")
    def validate_schedule_invariants(self) -> Schedule:
        if self.start_time >= self.end_time:
            raise ValueError("Schedule end_time must be after start_time.")

        pref_map: dict[str, time] = {}
        for slot in self.preferred_slots:
            if slot.task_id in pref_map:
                raise ValueError("Duplicate task_id in preferred_slots.")
            pref_map[slot.task_id] = slot.start_time

        seen_task_ids: set[str] = set()
        prev_end_mins: int | None = None
        win_start = self.start_time.hour * 60 + self.start_time.minute
        win_end = self.end_time.hour * 60 + self.end_time.minute

        for item in self.tasks:
            if item.task_id in seen_task_ids:
                raise ValueError(f"Duplicate scheduled task_id: {item.task_id}")
            seen_task_ids.add(item.task_id)

            item_start = item.start_time.hour * 60 + item.start_time.minute
            item_end = item.end_time.hour * 60 + item.end_time.minute

            if item_start < win_start or item_end > win_end:
                raise ValueError(
                    f"Scheduled task '{item.task_name}' falls outside schedule window."
                )

            if prev_end_mins is not None and item_start < prev_end_mins:
                raise ValueError(
                    "Scheduled tasks must be chronological and non-overlapping."
                )
            prev_end_mins = item_end

            if item.task_id in pref_map:
                if not item.is_preferred or item.start_time != pref_map[item.task_id]:
                    raise ValueError(
                        f"Scheduled task '{item.task_name}' violates its preferred slot."
                    )

        return self

    @property
    def window_minutes(self) -> int:
        return (self.end_time.hour * 60 + self.end_time.minute) - (
            self.start_time.hour * 60 + self.start_time.minute
        )

    @property
    def planned_minutes(self) -> int:
        return sum(t.duration_minutes for t in self.tasks)

    @property
    def free_minutes(self) -> int:
        return max(0, self.window_minutes - self.planned_minutes)


class PlanningDay(BaseModel):
    """Persisted same-day planning window metadata."""

    model_config = ConfigDict(extra="forbid")

    schedule_date: date
    start_time: time | None = None
    end_time: time | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def _parse_window_time(cls, value: Any) -> time | None:
        if value is None or value == "":
            return None
        return _ensure_minute_time(value)

    @model_validator(mode="after")
    def validate_pair(self) -> PlanningDay:
        if (self.start_time is None) != (self.end_time is None):
            raise ValueError(
                "Persisted planning day window must have both start_time and end_time, or neither."
            )
        if (
            self.start_time is not None
            and self.end_time is not None
            and self.start_time >= self.end_time
        ):
            raise ValueError("Planning window end_time must be after start_time.")
        return self
