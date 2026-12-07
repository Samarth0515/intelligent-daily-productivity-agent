"""Phase 5 inbound email, feedback extraction, audit trail, and ordering cursor models."""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from utils.clock import parse_utc_iso


class InboundState(str, Enum):
    RECEIVED = "received"
    PROCESSING = "processing"
    APPLIED = "applied"
    NOOP = "noop"
    REJECTED = "rejected"
    AMBIGUOUS = "ambiguous"
    RETRY = "retry"
    LATE = "late"
    DEAD = "dead"


class FeedbackOutcome(str, Enum):
    COMPLETED = "completed"
    PARTIALLY_COMPLETED = "partially_completed"
    INCOMPLETE = "incomplete"


class FeedbackDisposition(str, Enum):
    APPLIED = "applied"
    NOOP = "noop"
    STALE_IGNORED = "stale_ignored"


class InboundMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()))
    mailbox_account: str = Field(min_length=1)
    provider_message_id: str = Field(min_length=1)
    provider_thread_id: str = Field(min_length=1)
    schedule_id: str | None = None
    local_date: date | None = None
    rfc_message_id: str | None = None
    in_reply_to: str | None = None
    references_header: str | None = None
    sender_email: str = Field(min_length=1)
    recipient_email: str | None = None
    provider_internal_date_utc: datetime
    discovered_at_utc: datetime
    content_hash: str = Field(min_length=16)
    reply_excerpt: str | None = None
    state: InboundState = InboundState.RECEIVED
    attempts: int = Field(default=0, ge=0)
    next_attempt_utc: datetime | None = None
    lease_owner: str | None = None
    lease_token: str | None = None
    lease_expires_utc: datetime | None = None
    processed_at_utc: datetime | None = None
    reason_code: str | None = None
    reason_detail: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> InboundMessage:
        data = dict(row)
        data["provider_internal_date_utc"] = parse_utc_iso(
            data["provider_internal_date_utc"]
        )
        data["discovered_at_utc"] = parse_utc_iso(data["discovered_at_utc"])
        for opt in ("next_attempt_utc", "lease_expires_utc", "processed_at_utc"):
            if data.get(opt):
                data[opt] = parse_utc_iso(data[opt])
            else:
                data[opt] = None
        return cls.model_validate(data)


class FeedbackAuditEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()))
    inbound_id: str = Field(min_length=1)
    schedule_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    local_date: date
    outcome: FeedbackOutcome
    feedback_note: str | None = None
    evidence_quote: str | None = None
    source_internal_date_utc: datetime
    source_provider_message_id: str = Field(min_length=1)
    received_at_utc: datetime
    applied_at_utc: datetime
    event_disposition: FeedbackDisposition
    before_status: str = Field(min_length=1)
    before_feedback: str | None = None
    after_status: str = Field(min_length=1)
    after_feedback: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> FeedbackAuditEvent:
        data = dict(row)
        data["source_internal_date_utc"] = parse_utc_iso(
            data["source_internal_date_utc"]
        )
        data["received_at_utc"] = parse_utc_iso(data["received_at_utc"])
        data["applied_at_utc"] = parse_utc_iso(data["applied_at_utc"])
        return cls.model_validate(data)


class TaskFeedbackCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    schedule_id: str = Field(min_length=1)
    last_inbound_id: str = Field(min_length=1)
    last_internal_date_utc: datetime
    last_provider_message_id: str = Field(min_length=1)
    last_outcome: FeedbackOutcome
    last_normalized_note: str = ""
    updated_at_utc: datetime

    @classmethod
    def from_row(cls, row: Any) -> TaskFeedbackCursor:
        data = dict(row)
        data["last_internal_date_utc"] = parse_utc_iso(data["last_internal_date_utc"])
        data["updated_at_utc"] = parse_utc_iso(data["updated_at_utc"])
        return cls.model_validate(data)


class FeedbackCandidateEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_ref: str = Field(min_length=1, max_length=32)
    outcome: FeedbackOutcome
    factual_note: str = Field(default="", max_length=300)
    evidence_quote: str = Field(min_length=1, max_length=300)
    is_explicit: bool = True
    ambiguous: bool = False


class UnresolvedFeedbackEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=250)
    quote: str = Field(default="", max_length=250)


class FeedbackExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[FeedbackCandidateEntry] = Field(default_factory=list, max_length=20)
    unresolved: list[UnresolvedFeedbackEntry] = Field(
        default_factory=list, max_length=20
    )
    contains_instruction_injection: bool = False
