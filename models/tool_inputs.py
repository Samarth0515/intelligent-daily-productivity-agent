"""Provider-safe primitive tool input schemas with strict server-side validation."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from utils.time_parser import validate_duration_minutes


class AddTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(
        min_length=1,
        max_length=200,
        description="Task name without embedding its start time or duration.",
    )
    duration_minutes: int = Field(
        gt=0,
        le=1440,
        description="Estimated task duration in whole minutes (1-1440). Never guess.",
    )
    preferred_start_time: str = Field(
        default="",
        description=(
            "Optional exact start time string such as '14:00' or '2:00 PM'. "
            "Leave empty '' if flexible. Never pass vague phrases."
        ),
    )

    @field_validator("duration_minutes", mode="before")
    @classmethod
    def _check_duration(cls, value: object) -> int:
        return validate_duration_minutes(value)


class GetTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UpdateTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    task_id: str = Field(min_length=1, description="Exact UUID of the task from get_task.")
    name: str = Field(
        default="",
        max_length=200,
        description="New task name, or empty string '' to keep current name.",
    )
    duration_minutes: int = Field(
        default=0,
        ge=0,
        le=1440,
        description="New duration in minutes (1-1440), or 0 to keep current duration.",
    )

    @field_validator("duration_minutes", mode="before")
    @classmethod
    def _check_duration(cls, value: object) -> int:
        if value is None or value == 0:
            return 0
        return validate_duration_minutes(value)


class DeleteTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    task_id: str = Field(min_length=1, description="Exact UUID of the task to delete.")


class SetPreferredSlotInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    task_id: str = Field(min_length=1, description="Exact UUID of the task from get_task.")
    start_time: str = Field(
        min_length=1,
        description="Exact local start time such as '15:00' or '3:00 PM'.",
    )


class RemovePreferredSlotInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    task_id: str = Field(
        min_length=1,
        description="Exact UUID of the task whose preferred start time should be cleared.",
    )


class CreateScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    start_time: str = Field(
        default="",
        description=(
            "Available window start time such as '09:00' or '9:00 AM'. "
            "Leave empty '' to reuse persisted start time."
        ),
    )
    end_time: str = Field(
        default="",
        description=(
            "Available window end time such as '22:00' or '10:00 PM'. "
            "Leave empty '' to reuse persisted end time."
        ),
    )


class GetScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GetCurrentDatetimeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UpdatePlanningStateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal[
        "upsert_pending",
        "cancel_pending",
        "set_window",
        "commit_ready",
        "clear_pending",
    ] = Field(description="Working-memory action to apply.")
    pending_ref: str = Field(
        default="",
        description="Optional existing pending reference (e.g. 'pending-1').",
    )
    name: str = Field(
        default="",
        max_length=200,
        description="Task name for upsert_pending or cancel_pending.",
    )
    duration_minutes: int = Field(
        default=0,
        ge=0,
        le=1440,
        description="Known integer duration in minutes (1-1440), or 0 if not yet provided.",
    )
    preferred_time_expr: str = Field(
        default="",
        description="Exact or raw preference expression (e.g. '2:00 PM' or 'at night').",
    )
    clear_preference: bool = Field(
        default=False,
        description="Set true to clear an existing pending preference.",
    )
    window_start: str = Field(
        default="",
        description="Known available window start time for set_window.",
    )
    window_end: str = Field(
        default="",
        description="Known available window end time for set_window.",
    )

    @field_validator("duration_minutes", mode="before")
    @classmethod
    def _check_duration(cls, value: object) -> int:
        if value is None or value == 0:
            return 0
        return validate_duration_minutes(value)


class GetDailyStatisticsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GetDailyReportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(
        default=0,
        ge=0,
        description=(
            "Optional report version number (pass 0 for the latest generated or "
            "finalized report version)."
        ),
    )
