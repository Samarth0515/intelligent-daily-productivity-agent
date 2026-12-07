"""Deterministic fake mail transport for offline tests, worker demos, and fault injection."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from config import validate_email_address
from core.errors import (
    MailAuthError,
    MailPermanentError,
    MailSendUncertainError,
    MailTransientError,
)
from integrations.gmail_client import build_plain_text_mime, normalize_rfc_message_id
from models.automation import MailSendRequest, MailSendResult, SentMailLookupResult
from utils.clock import Clock, SystemClock


@dataclass
class FakeSentMessage:
    provider_message_id: str
    provider_thread_id: str
    rfc_message_id: str
    sender_account: str
    recipient_email: str
    subject: str
    body_text: str
    correlation_marker: str
    mail_kind: str
    local_date: str
    sent_at_utc: datetime
    raw_mime: bytes


class FakeMailTransport:
    """Deterministic fake mail transport supporting fault injection and Sent reconciliation."""

    transport_mode = "fake"

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        configured_account: str | None = None,
    ):
        self.clock = clock or SystemClock()
        self.configured_account = configured_account
        self.sent_messages: list[FakeSentMessage] = []
        self.send_attempts: list[MailSendRequest] = []
        self.lookup_calls: list[str] = []
        self.queued_faults: list[str] = []
        self.indexing_lag_remaining: dict[str, int] = {}
        self.account_mismatch: bool = False
        self._counter = 0

    def inject_fault(self, fault: str) -> None:
        """Queue one fault for the next send_message call.

        Supported faults:
          - 'auth': raises MailAuthError
          - 'transient': raises MailTransientError (definite non-acceptance)
          - 'permanent': raises MailPermanentError
          - 'timeout_after_accept': persists message in sent_messages, then raises MailSendUncertainError
          - 'timeout_before_accept': raises MailSendUncertainError without persisting message
        """
        self.queued_faults.append(fault)

    def set_indexing_lag(self, rfc_message_id: str, missing_checks: int) -> None:
        """Make the first `missing_checks` lookup calls return None before finding the message."""
        norm = normalize_rfc_message_id(rfc_message_id)
        self.indexing_lag_remaining[norm] = max(0, missing_checks)

    def validate_account(self, expected_email: str) -> str:
        expected_norm = validate_email_address(expected_email, field_name="expected_email")
        if self.account_mismatch:
            raise MailAuthError(
                f"Configured account ({expected_norm}) does not match fake mailbox."
            )
        if self.configured_account:
            actual = validate_email_address(
                self.configured_account, field_name="configured_account"
            )
            if actual != expected_norm:
                raise MailAuthError(
                    f"Configured account ({expected_norm}) does not match mailbox ({actual})."
                )
            return actual
        return expected_norm

    def send_message(self, request: MailSendRequest) -> MailSendResult:
        self.send_attempts.append(request)
        raw_mime = build_plain_text_mime(request)

        fault = self.queued_faults.pop(0) if self.queued_faults else None
        if fault == "auth":
            raise MailAuthError("Fake Gmail auth failure (reauth required).")
        if fault == "transient":
            raise MailTransientError(
                "Fake Gmail 429 rate limit.",
                retry_after_seconds=30.0,
            )
        if fault == "permanent":
            raise MailPermanentError("Fake Gmail 400 permanent rejection.")
        if fault == "timeout_before_accept":
            raise MailSendUncertainError("Fake network timeout before acceptance.")

        self._counter += 1
        provider_msg_id = f"fake-msg-{self._counter:04d}"
        provider_thread_id = f"fake-thread-{self._counter:04d}"
        sent_at = self.clock.now_utc()
        norm_mid = normalize_rfc_message_id(request.rfc_message_id)

        self.sent_messages.append(
            FakeSentMessage(
                provider_message_id=provider_msg_id,
                provider_thread_id=provider_thread_id,
                rfc_message_id=norm_mid,
                sender_account=request.sender_account.lower(),
                recipient_email=request.recipient_email.lower(),
                subject=request.subject,
                body_text=request.body_text,
                correlation_marker=request.correlation_marker,
                mail_kind=request.mail_kind.value,
                local_date=request.local_date.isoformat(),
                sent_at_utc=sent_at,
                raw_mime=raw_mime,
            )
        )

        if fault == "timeout_after_accept":
            raise MailSendUncertainError(
                "Fake timeout after provider accepted message (crash/drop simulation)."
            )

        return MailSendResult(
            provider_message_id=provider_msg_id,
            provider_thread_id=provider_thread_id,
            rfc_message_id=norm_mid,
            sent_at_utc=sent_at,
        )

    def find_sent_by_rfc_message_id(
        self,
        rfc_message_id: str,
        *,
        expected_sender: str,
        expected_recipient: str,
    ) -> SentMailLookupResult | None:
        norm_mid = normalize_rfc_message_id(rfc_message_id)
        self.lookup_calls.append(norm_mid)

        lag = self.indexing_lag_remaining.get(norm_mid, 0)
        if lag > 0:
            self.indexing_lag_remaining[norm_mid] = lag - 1
            return None

        exp_sender = expected_sender.strip().lower()
        exp_recipient = expected_recipient.strip().lower()
        for msg in self.sent_messages:
            if (
                msg.rfc_message_id.lower() == norm_mid.lower()
                and msg.sender_account == exp_sender
                and msg.recipient_email == exp_recipient
            ):
                return SentMailLookupResult(
                    provider_message_id=msg.provider_message_id,
                    provider_thread_id=msg.provider_thread_id,
                    rfc_message_id=msg.rfc_message_id,
                    sender_account=msg.sender_account,
                    recipient_email=msg.recipient_email,
                    sent_at_utc=msg.sent_at_utc,
                )
        return None

    def get_thread(self, thread_id: str) -> dict[str, Any]:
        msgs = [m for m in self.sent_messages if m.provider_thread_id == thread_id]
        return {
            "id": thread_id,
            "messages": [
                {
                    "id": m.provider_message_id,
                    "threadId": m.provider_thread_id,
                    "rfc_message_id": m.rfc_message_id,
                    "subject": m.subject,
                }
                for m in msgs
            ],
        }
