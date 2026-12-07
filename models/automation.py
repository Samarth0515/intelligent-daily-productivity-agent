"""Phase 4 automation, durable event, mail outbox, worker lease, and health models."""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from utils.clock import parse_utc_iso
from utils.time_parser import parse_time


class TransportMode(str, Enum):
    FAKE = "fake"
    GMAIL = "gmail"


class EnrollmentStatus(str, Enum):
    ACTIVE = "active"
    FROZEN = "frozen"
    DISABLED = "disabled"


class AutomationEventKind(str, Enum):
    TASK_END = "TASK_END"
    TASK_START = "TASK_START"
    REMINDER = "REMINDER"
    FINAL_FEEDBACK_REQUEST = "FINAL_FEEDBACK_REQUEST"
    DAY_CUTOFF = "DAY_CUTOFF"


EVENT_PRIORITIES: dict[AutomationEventKind, int] = {
    AutomationEventKind.TASK_END: 10,
    AutomationEventKind.TASK_START: 20,
    AutomationEventKind.REMINDER: 30,
    AutomationEventKind.FINAL_FEEDBACK_REQUEST: 40,
    AutomationEventKind.DAY_CUTOFF: 50,
}


class AutomationEventState(str, Enum):
    PENDING = "pending"
    LEASED = "leased"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"


class MailKind(str, Enum):
    REMINDER = "REMINDER"
    FINAL_FEEDBACK_REQUEST = "FINAL_FEEDBACK_REQUEST"
    DAILY_REPORT = "DAILY_REPORT"


class OutboxState(str, Enum):
    QUEUED = "queued"
    SENDING = "sending"
    SENT = "sent"
    RETRY = "retry"
    UNKNOWN = "unknown"
    DEAD = "dead"
    SKIPPED = "skipped"


class WorkerStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    AUTH_REQUIRED = "auth_required"
    STOPPED = "stopped"
    ERROR = "error"


class AutomationDay(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schedule_id: str = Field(min_length=1)
    local_date: date
    timezone: str = Field(min_length=1)
    activated_at: datetime
    cutoff_utc: datetime
    last_task_end_utc: datetime
    transport_mode: TransportMode
    sender_account: str = Field(min_length=1)
    recipient_email: str = Field(min_length=1)
    feature_level: int = Field(default=4, ge=4, le=6)
    enrollment_status: EnrollmentStatus = EnrollmentStatus.ACTIVE
    frozen_at: datetime | None = None
    freeze_reason: str | None = None
    correlation_marker: str = Field(min_length=1)

    @field_validator("activated_at", "cutoff_utc", "last_task_end_utc", mode="before")
    @classmethod
    def _parse_required_utc(cls, value: Any) -> datetime:
        return parse_utc_iso(value)

    @field_validator("frozen_at", mode="before")
    @classmethod
    def _parse_optional_utc(cls, value: Any) -> datetime | None:
        if value is None or value == "":
            return None
        return parse_utc_iso(value)


class AutomationTaskSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()))
    schedule_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    task_order: int = Field(ge=0)
    task_name: str = Field(min_length=1, max_length=200)
    duration_minutes: int = Field(gt=0, le=1440)
    start_time_local: time
    end_time_local: time
    start_time_utc: datetime
    end_time_utc: datetime
    is_preferred: bool = False

    @field_validator("start_time_local", "end_time_local", mode="before")
    @classmethod
    def _parse_local_times(cls, value: Any) -> time:
        return parse_time(value)

    @field_validator("start_time_utc", "end_time_utc", mode="before")
    @classmethod
    def _parse_utc_times(cls, value: Any) -> datetime:
        return parse_utc_iso(value)


class AutomationEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()))
    event_key: str = Field(min_length=1)
    schedule_id: str = Field(min_length=1)
    local_date: date
    task_id: str | None = None
    event_kind: AutomationEventKind
    due_at_utc: datetime
    priority: int = Field(ge=0)
    state: AutomationEventState = AutomationEventState.PENDING
    attempts: int = Field(default=0, ge=0)
    next_attempt_utc: datetime | None = None
    lease_owner: str | None = None
    lease_token: str | None = None
    lease_expires_utc: datetime | None = None
    processed_at_utc: datetime | None = None
    error_code: str | None = None
    error_detail: str | None = None

    @field_validator("due_at_utc", mode="before")
    @classmethod
    def _parse_due(cls, value: Any) -> datetime:
        return parse_utc_iso(value)

    @field_validator(
        "next_attempt_utc", "lease_expires_utc", "processed_at_utc", mode="before"
    )
    @classmethod
    def _parse_opt_utc(cls, value: Any) -> datetime | None:
        if value is None or value == "":
            return None
        return parse_utc_iso(value)


class MailOutboxItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()))
    message_key: str = Field(min_length=1)
    schedule_id: str = Field(min_length=1)
    local_date: date
    event_id: str | None = None
    mail_kind: MailKind
    transport_mode: TransportMode
    sender_account: str = Field(min_length=1)
    recipient_email: str = Field(min_length=1)
    subject: str = Field(min_length=1, max_length=300)
    body_text: str = Field(min_length=1)
    rfc_message_id: str = Field(min_length=3)
    correlation_marker: str = Field(min_length=1)
    task_id: str | None = None
    report_version: int | None = Field(default=None, ge=1)
    not_after_utc: datetime | None = None
    created_at_utc: datetime
    due_at_utc: datetime
    state: OutboxState = OutboxState.QUEUED
    attempts: int = Field(default=0, ge=0)
    next_attempt_utc: datetime | None = None
    lease_owner: str | None = None
    lease_token: str | None = None
    lease_expires_utc: datetime | None = None
    provider_message_id: str | None = None
    provider_thread_id: str | None = None
    sent_at_utc: datetime | None = None
    last_error_code: str | None = None
    last_error_detail: str | None = None
    updated_at_utc: datetime

    @field_validator("created_at_utc", "due_at_utc", "updated_at_utc", mode="before")
    @classmethod
    def _parse_req_utc(cls, value: Any) -> datetime:
        return parse_utc_iso(value)

    @field_validator(
        "not_after_utc",
        "next_attempt_utc",
        "lease_expires_utc",
        "sent_at_utc",
        mode="before",
    )
    @classmethod
    def _parse_opt_utc(cls, value: Any) -> datetime | None:
        if value is None or value == "":
            return None
        return parse_utc_iso(value)


class WorkerLease(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_id: str | None = None
    fencing_token: int = Field(default=0, ge=0)
    acquired_at_utc: datetime | None = None
    expires_at_utc: datetime | None = None
    last_heartbeat_utc: datetime | None = None
    released_at_utc: datetime | None = None

    @field_validator(
        "acquired_at_utc",
        "expires_at_utc",
        "last_heartbeat_utc",
        "released_at_utc",
        mode="before",
    )
    @classmethod
    def _parse_opt_utc(cls, value: Any) -> datetime | None:
        if value is None or value == "":
            return None
        return parse_utc_iso(value)


class WorkerHealth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_status: WorkerStatus = WorkerStatus.IDLE
    owner_id: str | None = None
    fencing_token: int = Field(default=0, ge=0)
    transport_mode: str | None = None
    database_path_hint: str | None = None
    timezone_name: str | None = None
    last_tick_started_utc: datetime | None = None
    last_tick_finished_utc: datetime | None = None
    last_success_utc: datetime | None = None
    last_error_code: str | None = None
    last_error_detail: str | None = None
    ticks_total: int = Field(default=0, ge=0)
    events_processed_total: int = Field(default=0, ge=0)
    emails_sent_total: int = Field(default=0, ge=0)
    emails_skipped_total: int = Field(default=0, ge=0)
    emails_failed_total: int = Field(default=0, ge=0)
    updated_at_utc: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator(
        "last_tick_started_utc",
        "last_tick_finished_utc",
        "last_success_utc",
        "updated_at_utc",
        mode="before",
    )
    @classmethod
    def _parse_opt_utc(cls, value: Any) -> datetime | None:
        if value is None or value == "":
            return None
        return parse_utc_iso(value)


class MailSendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sender_account: str = Field(min_length=1)
    recipient_email: str = Field(min_length=1)
    subject: str = Field(min_length=1, max_length=300)
    body_text: str = Field(min_length=1)
    rfc_message_id: str = Field(min_length=3)
    correlation_marker: str = Field(min_length=1)
    mail_kind: MailKind
    local_date: date


class MailSendResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_message_id: str = Field(min_length=1)
    provider_thread_id: str = Field(min_length=1)
    rfc_message_id: str = Field(min_length=3)
    sent_at_utc: datetime

    @field_validator("sent_at_utc", mode="before")
    @classmethod
    def _parse_sent(cls, value: Any) -> datetime:
        return parse_utc_iso(value)


class SentMailLookupResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_message_id: str = Field(min_length=1)
    provider_thread_id: str = Field(min_length=1)
    rfc_message_id: str = Field(min_length=3)
    sender_account: str
    recipient_email: str
    sent_at_utc: datetime | None = None

    @field_validator("sent_at_utc", mode="before")
    @classmethod
    def _parse_opt_sent(cls, value: Any) -> datetime | None:
        if value is None or value == "":
            return None
        return parse_utc_iso(value)
