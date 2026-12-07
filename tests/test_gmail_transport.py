"""Mocked Gmail API client and OAuth credential management tests (no network)."""

from __future__ import annotations

import base64
import json
from datetime import date
from types import SimpleNamespace

import pytest

from config import AutomationSettings
from core.errors import (
    MailAuthError,
    MailPermanentError,
    MailSendUncertainError,
    MailTransientError,
)
from integrations.gmail_auth import (
    GMAIL_SCOPES,
    atomic_write_token_file,
    check_gmail_auth_status,
    load_gmail_credentials,
)
from integrations.gmail_client import GmailClient, build_rfc_message_id
from models.automation import MailKind, MailSendRequest


class _FakeHttpError(Exception):
    def __init__(self, status: int, reasons: list[str] | None = None, retry_after: str | None = None):
        super().__init__(f"HTTP {status}")
        self.resp = {"status": str(status)}
        if retry_after is not None:
            self.resp["retry-after"] = retry_after
        payload = {"error": {"errors": [{"reason": r} for r in (reasons or [])]}}
        self.content = json.dumps(payload).encode("utf-8")


class _Exec:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class _FakeUsersResource:
    def __init__(self, *, profile_email="agent@example.com", send_fn=None, list_fn=None, get_fn=None, thread_fn=None):
        self._profile_email = profile_email
        self._send_fn = send_fn
        self._list_fn = list_fn
        self._get_fn = get_fn
        self._thread_fn = thread_fn
        self.sent_bodies = []

    def getProfile(self, userId="me"):
        return _Exec(lambda: {"emailAddress": self._profile_email})

    def messages(self):
        parent = self

        class _Msgs:
            def send(self, userId="me", body=None):
                parent.sent_bodies.append(body)
                if parent._send_fn:
                    return _Exec(lambda: parent._send_fn(body))
                return _Exec(lambda: {"id": "gm-100", "threadId": "th-100"})

            def list(self, **kwargs):
                return _Exec(lambda: parent._list_fn(kwargs) if parent._list_fn else {"messages": []})

            def get(self, **kwargs):
                return _Exec(lambda: parent._get_fn(kwargs) if parent._get_fn else {})

        return _Msgs()

    def threads(self):
        parent = self

        class _Threads:
            def get(self, **kwargs):
                return _Exec(lambda: parent._thread_fn(kwargs) if parent._thread_fn else {"id": kwargs["id"]})

        return _Threads()


class _FakeService:
    def __init__(self, users_res: _FakeUsersResource):
        self._users = users_res

    def users(self):
        return self._users


def _make_settings(tmp_path) -> AutomationSettings:
    return AutomationSettings(
        database_path=tmp_path / "test.db",
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="gmail",
        gmail_credentials_path=tmp_path / "credentials.json",
        gmail_token_path=tmp_path / "token.json",
        gmail_account="agent@example.com",
        recipient_email="user@example.com",
    )


def _sample_request() -> MailSendRequest:
    return MailSendRequest(
        sender_account="agent@example.com",
        recipient_email="user@example.com",
        subject="Upcoming Task in 10m: DSA [PDAY-1]",
        body_text="Your task DSA starts in 10 minutes.",
        rfc_message_id=build_rfc_message_id("sched:REMINDER:t1", "agent@example.com"),
        correlation_marker="PDAY-1",
        mail_kind=MailKind.REMINDER,
        local_date=date(2026, 12, 3),
    )


def test_gmail_client_mime_send_account_validation_and_sent_lookup(tmp_path):
    settings = _make_settings(tmp_path)
    req = _sample_request()

    users_res = _FakeUsersResource(
        profile_email="agent@example.com",
        list_fn=lambda kw: {"messages": [{"id": "gm-100"}]},
        get_fn=lambda kw: {
            "id": "gm-100",
            "threadId": "th-100",
            "internalDate": "1796287200000",
            "payload": {
                "headers": [
                    {"name": "Message-ID", "value": req.rfc_message_id},
                    {"name": "From", "value": "Agent <agent@example.com>"},
                    {"name": "To", "value": "user@example.com"},
                ]
            },
        },
    )
    client = GmailClient(
        settings,
        credentials_loader=lambda _s: SimpleNamespace(valid=True, scopes=list(GMAIL_SCOPES)),
        service_factory=lambda _c, _t: _FakeService(users_res),
        sleep_fn=lambda _s: None,
    )

    assert client.validate_account("Agent@Example.com") == "agent@example.com"
    sent = client.send_message(req)
    assert sent.provider_message_id == "gm-100"
    assert sent.provider_thread_id == "th-100"

    raw_bytes = base64.urlsafe_b64decode(users_res.sent_bodies[0]["raw"].encode("ascii"))
    raw_text = raw_bytes.decode("utf-8")
    assert f"Message-ID: {req.rfc_message_id}" in raw_text
    assert "X-Productivity-Correlation: PDAY-1" in raw_text
    assert "Auto-Submitted: auto-generated" in raw_text

    looked_up = client.find_sent_by_rfc_message_id(
        req.rfc_message_id,
        expected_sender="agent@example.com",
        expected_recipient="user@example.com",
    )
    assert looked_up is not None
    assert looked_up.provider_message_id == "gm-100"

    # Mismatched mailbox fails closed
    wrong_users = _FakeUsersResource(profile_email="other@example.com")
    wrong_client = GmailClient(
        settings,
        credentials_loader=lambda _s: SimpleNamespace(valid=True, scopes=list(GMAIL_SCOPES)),
        service_factory=lambda _c, _t: _FakeService(wrong_users),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(MailAuthError, match="does not match"):
        wrong_client.validate_account("agent@example.com")


def test_gmail_client_error_classification_and_read_retry(tmp_path):
    settings = _make_settings(tmp_path)
    req = _sample_request()

    def _make_client(send_fn=None, list_fn=None):
        users_res = _FakeUsersResource(send_fn=send_fn, list_fn=list_fn)
        return GmailClient(
            settings,
            credentials_loader=lambda _s: SimpleNamespace(valid=True, scopes=list(GMAIL_SCOPES)),
            service_factory=lambda _c, _t: _FakeService(users_res),
            sleep_fn=lambda _s: None,
        )

    with pytest.raises(MailAuthError):
        _make_client(send_fn=lambda _b: (_ for _ in ()).throw(_FakeHttpError(401))).send_message(req)

    with pytest.raises(MailTransientError) as exc_429:
        _make_client(
            send_fn=lambda _b: (_ for _ in ()).throw(_FakeHttpError(429, retry_after="42"))
        ).send_message(req)
    assert exc_429.value.retry_after_seconds == 42.0

    with pytest.raises(MailPermanentError):
        _make_client(send_fn=lambda _b: (_ for _ in ()).throw(_FakeHttpError(400))).send_message(req)

    with pytest.raises(MailSendUncertainError):
        _make_client(send_fn=lambda _b: (_ for _ in ()).throw(_FakeHttpError(503))).send_message(req)

    with pytest.raises(MailSendUncertainError):
        _make_client(send_fn=lambda _b: (_ for _ in ()).throw(TimeoutError("timed out"))).send_message(req)

    # Safe read retries on 429 with Retry-After and succeeds
    calls = {"n": 0}

    def _flaky_list(_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _FakeHttpError(429, retry_after="2")
        return {"messages": []}

    sleeps: list[float] = []
    flaky_client = GmailClient(
        settings,
        credentials_loader=lambda _s: SimpleNamespace(valid=True, scopes=list(GMAIL_SCOPES)),
        service_factory=lambda _c, _t: _FakeService(_FakeUsersResource(list_fn=_flaky_list)),
        sleep_fn=lambda s: sleeps.append(s),
    )
    assert (
        flaky_client.find_sent_by_rfc_message_id(
            req.rfc_message_id,
            expected_sender="agent@example.com",
            expected_recipient="user@example.com",
        )
        is None
    )
    assert calls["n"] == 2
    assert sleeps == [2.0]


def test_gmail_auth_missing_and_scope_validation(tmp_path):
    settings = _make_settings(tmp_path)
    status_missing = check_gmail_auth_status(settings)
    assert status_missing["ready"] is False
    assert status_missing["code"] == "MAIL_AUTH_REQUIRED"

    # Missing scope fails closed
    bad_token = {
        "token": "ya29.fake",
        "refresh_token": "1//fake",
        "client_id": "cid",
        "client_secret": "csec",
        "scopes": ["https://www.googleapis.com/auth/gmail.send"],
    }
    atomic_write_token_file(settings.gmail_token_path, json.dumps(bad_token))
    with pytest.raises(MailAuthError, match="missing required minimal scopes"):
        load_gmail_credentials(settings.gmail_token_path)
