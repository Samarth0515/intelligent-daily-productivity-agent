"""Tests for R14-R16: MIME/HTML/quoted parsing, self-mail exclusion, and correlation checks."""

from __future__ import annotations

import base64
from datetime import date, datetime
from zoneinfo import ZoneInfo

from integrations.fake_mail import FakeMailTransport
from models.automation import AutomationDay, TransportMode
from services.mail_parser import (
    parse_gmail_thread_message,
    validate_correlation_and_eligibility,
)
from utils.clock import FixedClock

TZ = ZoneInfo("Asia/Kolkata")


def _sample_day(*, sender: str = "user@example.com", recipient: str = "user@example.com") -> AutomationDay:
    return AutomationDay(
        schedule_id="sched-1",
        local_date=date(2026, 12, 3),
        timezone="Asia/Kolkata",
        activated_at=datetime(2026, 12, 3, 3, 0, tzinfo=ZoneInfo("UTC")),
        cutoff_utc=datetime(2026, 12, 3, 18, 29, tzinfo=ZoneInfo("UTC")),
        last_task_end_utc=datetime(2026, 12, 3, 13, 30, tzinfo=ZoneInfo("UTC")),
        transport_mode=TransportMode.FAKE,
        sender_account=sender,
        recipient_email=recipient,
        feature_level=5,
        correlation_marker="PDAY-20261203-sched-1",
    )


def test_r14_self_mail_excludes_app_outbound_and_accepts_human_reply():
    clock = FixedClock(datetime(2026, 12, 3, 10, 5, tzinfo=TZ))
    day = _sample_day(sender="me@example.com", recipient="me@example.com")
    fake = FakeMailTransport(clock=clock, configured_account="me@example.com")

    app_outbound = {
        "id": "out-1",
        "threadId": "th-1",
        "internalDate": str(int(clock.now_utc().timestamp() * 1000)),
        "labelIds": ["SENT"],
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "me@example.com"},
                {"name": "To", "value": "me@example.com"},
                {"name": "Subject", "value": "Upcoming Task [PDAY-20261203-sched-1]"},
                {"name": "Message-ID", "value": "<p4.outbound1@example.com>"},
                {"name": "X-Productivity-Mail-Kind", "value": "REMINDER"},
            ],
            "body": {"data": base64.urlsafe_b64encode(b"Reminder text").decode("ascii")},
        },
    }
    parsed_app = parse_gmail_thread_message(
        app_outbound,
        known_outbox_provider_ids={"out-1"},
        known_outbox_rfc_ids={"<p4.outbound1@example.com>"},
    )
    assert parsed_app.is_app_authored is True

    # Human self-reply has SENT+INBOX labels and same From/To, but NOT app header/ID
    human_reply = fake.inject_reply(
        thread_id="th-1",
        sender_email="me@example.com",
        recipient_email="me@example.com",
        subject="Re: Upcoming Task [PDAY-20261203-sched-1]",
        in_reply_to="<p4.outbound1@example.com>",
        body_text="DSA: completed\n\nOn Thu, Dec 3, 2026 at 8:50 AM wrote:\n> Reminder text",
        label_ids=["SENT", "INBOX"],
    )
    parsed_human = parse_gmail_thread_message(
        human_reply,
        known_outbox_provider_ids={"out-1"},
        known_outbox_rfc_ids={"<p4.outbound1@example.com>"},
    )
    assert parsed_human.is_app_authored is False
    assert parsed_human.extracted_text == "DSA: completed"

    eligible, _, code = validate_correlation_and_eligibility(
        parsed_human,
        day=day,
        known_thread_id="th-1",
        known_outbox_rfc_ids={"<p4.outbound1@example.com>"},
        mailbox_account="me@example.com",
    )
    assert eligible is True
    assert code == "OK"


def test_r15_rejects_wrong_sender_auto_reply_forward_unknown_thread_and_spoofed_reply_to():
    clock = FixedClock(datetime(2026, 12, 3, 10, 5, tzinfo=TZ))
    day = _sample_day(sender="agent@example.com", recipient="user@example.com")
    fake = FakeMailTransport(clock=clock)
    known_rfc = {"<p4.out@example.com>"}

    cases = [
        (
            "UNAUTHORIZED_SENDER",
            dict(
                thread_id="th-1",
                sender_email="attacker@evil.com",
                recipient_email="agent@example.com",
                subject="Re: [PDAY-20261203-sched-1]",
                in_reply_to="<p4.out@example.com>",
                body_text="DSA: completed",
            ),
        ),
        (
            "AUTO_REPLY_REJECTED",
            dict(
                thread_id="th-1",
                sender_email="user@example.com",
                recipient_email="agent@example.com",
                subject="Out of Office",
                in_reply_to="<p4.out@example.com>",
                body_text="I am away",
                extra_headers={"Auto-Submitted": "auto-replied"},
            ),
        ),
        (
            "FORWARD_REJECTED",
            dict(
                thread_id="th-1",
                sender_email="user@example.com",
                recipient_email="agent@example.com",
                subject="Fwd: Reminder",
                in_reply_to="<p4.out@example.com>",
                body_text="DSA: completed",
            ),
        ),
        (
            "MISMATCHED_REPLY_TO",
            dict(
                thread_id="th-1",
                sender_email="user@example.com",
                recipient_email="agent@example.com",
                reply_to="spoof@evil.com",
                subject="Re: Reminder",
                in_reply_to="<p4.out@example.com>",
                body_text="DSA: completed",
            ),
        ),
        (
            "MISSING_CORRELATION",
            dict(
                thread_id="th-1",
                sender_email="user@example.com",
                recipient_email="agent@example.com",
                subject="Random email",
                body_text="DSA: completed",
            ),
        ),
    ]

    for expected_code, kwargs in cases:
        msg = fake.inject_reply(**kwargs)
        parsed = parse_gmail_thread_message(
            msg,
            known_outbox_provider_ids=set(),
            known_outbox_rfc_ids=known_rfc,
        )
        ok, state, code = validate_correlation_and_eligibility(
            parsed,
            day=day,
            known_thread_id="th-1",
            known_outbox_rfc_ids=known_rfc,
            mailbox_account="agent@example.com",
        )
        assert ok is False
        assert state == "rejected"
        assert code == expected_code


def test_r16_mime_html_attachments_quotes_malformed_and_oversize():
    clock = FixedClock(datetime(2026, 12, 3, 10, 5, tzinfo=TZ))
    day = _sample_day(sender="agent@example.com", recipient="user@example.com")
    fake = FakeMailTransport(clock=clock)
    known_rfc = {"<p4.out@example.com>"}

    # HTML-only multipart with attachment + script tag -> script stripped, attachment ignored
    html_msg = fake.inject_reply(
        thread_id="th-1",
        sender_email="user@example.com",
        recipient_email="agent@example.com",
        subject="Re: Check-in",
        in_reply_to="<p4.out@example.com>",
        html_body=(
            "<html><head><style>p{}</style></head><body>"
            "<script>alert(1)</script>"
            "<p>DSA: completed</p>"
            "<p>-- </p><p>Sent from phone</p>"
            "</body></html>"
        ),
        attachments=[
            {
                "partId": "2",
                "filename": "payload.exe",
                "mimeType": "application/octet-stream",
                "body": {"attachmentId": "att-1", "size": 1024},
            }
        ],
    )
    parsed_html = parse_gmail_thread_message(
        html_msg, known_outbox_provider_ids=set(), known_outbox_rfc_ids=known_rfc
    )
    assert "alert(1)" not in parsed_html.extracted_text
    assert parsed_html.extracted_text == "DSA: completed"

    # Interleaved ambiguous quote boundary -> flagged ambiguous, no mutation
    ambig_quote = fake.inject_reply(
        thread_id="th-1",
        sender_email="user@example.com",
        recipient_email="agent@example.com",
        subject="Re: Check-in",
        in_reply_to="<p4.out@example.com>",
        body_text="> Earlier quote\nDSA: completed\n> More quote",
    )
    parsed_ambig = parse_gmail_thread_message(
        ambig_quote, known_outbox_provider_ids=set(), known_outbox_rfc_ids=known_rfc
    )
    assert parsed_ambig.reject_code == "AMBIGUOUS_QUOTE_BOUNDARY"

    # Oversize payload -> rejected cleanly
    big_msg = fake.inject_reply(
        thread_id="th-1",
        sender_email="user@example.com",
        recipient_email="agent@example.com",
        subject="Re: Check-in",
        in_reply_to="<p4.out@example.com>",
        body_text="A" * 20000,
    )
    parsed_big = parse_gmail_thread_message(
        big_msg,
        known_outbox_provider_ids=set(),
        known_outbox_rfc_ids=known_rfc,
        max_inbound_bytes=16384,
    )
    assert parsed_big.reject_code == "OVERSIZE_MESSAGE"

    # Malformed base64 / missing payload -> rejected cleanly without raising
    parsed_malformed = parse_gmail_thread_message(
        {
            "id": "bad-1",
            "threadId": "th-1",
            "internalDate": str(int(clock.now_utc().timestamp() * 1000)),
            "payload": {
                "mimeType": "text/plain",
                "headers": [{"name": "From", "value": "user@example.com"}],
                "body": {"data": "!!!not-base64!!!"},
            },
        },
        known_outbox_provider_ids=set(),
        known_outbox_rfc_ids=known_rfc,
    )
    assert parsed_malformed.reject_code in {"MALFORMED_MIME", "EMPTY_BODY"}
