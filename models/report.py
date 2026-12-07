"""Phase 6 daily report parent, immutable version, and deterministic metrics models."""

from __future__ import annotations

import json
from datetime import date, datetime
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from utils.clock import parse_utc_iso


class ReportState(str, Enum):
    NOT_GENERATED = "not_generated"
    GENERATED = "generated"
    FINALIZED = "finalized"


class ReportGenerationReason(str, Enum):
    LAST_TASK_END_READY = "last_task_end_ready"
    LAST_TASK_FEEDBACK_ARRIVED = "last_task_feedback_arrived"
    FEEDBACK_REVISION = "feedback_revision"
    CUTOFF_FINALIZATION = "cutoff_finalization"
    RECOVERY_FINALIZATION = "recovery_finalization"


class ReportTaskEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    task_order: int = Field(ge=0)
    task_name: str = Field(min_length=1)
    start_time_local: str = Field(min_length=1)
    end_time_local: str = Field(min_length=1)
    duration_minutes: int = Field(gt=0)
    is_preferred: bool = False
    status: str = Field(min_length=1)
    feedback_note: str | None = None


class DailyReportMetrics(BaseModel):
    """Canonical deterministic metrics derived strictly from snapshot + task feedback."""

    model_config = ConfigDict(extra="forbid")

    schedule_id: str = Field(min_length=1)
    local_date: date
    timezone: str = Field(min_length=1)
    window_start_local: str = Field(min_length=1)
    window_end_local: str = Field(min_length=1)
    window_minutes: int = Field(ge=0)
    free_minutes: int = Field(ge=0)
    planned_count: int = Field(ge=0)
    planned_minutes: int = Field(ge=0)
    completed_count: int = Field(ge=0)
    partially_completed_count: int = Field(ge=0)
    incomplete_count: int = Field(ge=0)
    unconfirmed_count: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    in_window_count: int = Field(ge=0)
    awaiting_feedback_count: int = Field(ge=0)
    confirmed_feedback_count: int = Field(ge=0)
    confirmed_feedback_coverage_pct: str
    completion_rate_pct: str
    remaining_not_fully_completed_count: int = Field(ge=0)
    completed_planned_minutes: int = Field(ge=0)
    partially_completed_planned_minutes: int = Field(ge=0)
    incomplete_planned_minutes: int = Field(ge=0)
    unconfirmed_planned_minutes: int = Field(ge=0)
    task_entries: list[ReportTaskEntry] = Field(default_factory=list)


class ReportNarrativeOutput(BaseModel):
    """Restricted structured narrative output (verified against canonical metrics)."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1, max_length=1200)
    next_day_suggestions: list[str] = Field(default_factory=list, max_length=5)


class DailyReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schedule_id: str = Field(min_length=1)
    local_date: date
    state: ReportState
    current_version: int = Field(ge=1)
    latest_meaningful_digest: str = Field(min_length=16)
    cutoff_utc: datetime
    finalized_at_utc: datetime | None = None
    created_at_utc: datetime
    updated_at_utc: datetime

    @classmethod
    def from_row(cls, row: Any) -> DailyReport:
        data = dict(row)
        data["cutoff_utc"] = parse_utc_iso(data["cutoff_utc"])
        data["created_at_utc"] = parse_utc_iso(data["created_at_utc"])
        data["updated_at_utc"] = parse_utc_iso(data["updated_at_utc"])
        data["finalized_at_utc"] = (
            parse_utc_iso(data["finalized_at_utc"])
            if data.get("finalized_at_utc")
            else None
        )
        return cls.model_validate(data)


class ReportVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()))
    schedule_id: str = Field(min_length=1)
    local_date: date
    version: int = Field(ge=1)
    is_final_version: bool = False
    generation_reason: ReportGenerationReason
    meaningful_digest: str = Field(min_length=16)
    metrics: DailyReportMetrics
    narrative_summary: str = Field(min_length=1)
    suggestions: list[str] = Field(default_factory=list)
    narrative_source: str = Field(default="deterministic")
    trigger_inbound_id: str | None = None
    feedback_event_ids: list[str] = Field(default_factory=list)
    created_at_utc: datetime

    @classmethod
    def from_row(cls, row: Any) -> ReportVersion:
        data = dict(row)
        return cls.model_validate(
            {
                "id": data["id"],
                "schedule_id": data["schedule_id"],
                "local_date": data["local_date"],
                "version": int(data["version"]),
                "is_final_version": bool(data["is_final_version"]),
                "generation_reason": data["generation_reason"],
                "meaningful_digest": data["meaningful_digest"],
                "metrics": DailyReportMetrics.model_validate_json(data["metrics_json"]),
                "narrative_summary": data["narrative_summary"],
                "suggestions": json.loads(data["suggestions_json"]),
                "narrative_source": data["narrative_source"],
                "trigger_inbound_id": data.get("trigger_inbound_id"),
                "feedback_event_ids": json.loads(data["feedback_event_ids_json"]),
                "created_at_utc": parse_utc_iso(data["created_at_utc"]),
            }
        )
