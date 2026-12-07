"""MailTransport protocol, MIME builder, and thread-confined Gmail API client."""

from __future__ import annotations

import base64
import hashlib
import json
import random
import socket
import threading
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any, Callable, Protocol

from config import AutomationSettings, validate_email_address
from core.errors import (
    MailAuthError,
    MailPermanentError,
    MailSendUncertainError,
    MailTransientError,
)
from core.logging_utils import get_logger, log_event
from integrations.gmail_auth import load_gmail_credentials
from models.automation import MailSendRequest, MailSendResult, SentMailLookupResult

_LOGGER = get_logger("productivity_agent.gmail_client")


class MailTransport(Protocol):
    """Protocol implemented by GmailClient and deterministic FakeMailTransport."""

    @property
    def transport_mode(self) -> str: ...

    def validate_account(self, expected_email: str) -> str: ...

    def send_message(self, request: MailSendRequest) -> MailSendResult: ...

    def find_sent_by_rfc_message_id(
        self,
        rfc_message_id: str,
        *,
        expected_sender: str,
        expected_recipient: str,
    ) -> SentMailLookupResult | None: ...

    def get_thread(
        self, thread_id: str, *, payload_format: str = "full"
    ) -> dict[str, Any]: ...


def assert_safe_header_value(value: str, *, field_name: str) -> str:
    """Reject CR/LF/NUL characters to prevent MIME header injection."""
    cleaned = (value or "").strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise MailPermanentError(
            f"Unsafe control characters detected in {field_name}."
        )
    if not cleaned:
        raise MailPermanentError(f"Email {field_name} cannot be empty.")
    return cleaned


def sanitize_body_text(text: str) -> str:
    """Normalize plain-text body while stripping unsafe NUL/control characters."""
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return "".join(
        ch for ch in cleaned if ch == "\n" or ch == "\t" or ord(ch) >= 32
    ).strip()


def normalize_rfc_message_id(raw_id: str) -> str:
    cleaned = assert_safe_header_value(raw_id, field_name="Message-ID")
    if not cleaned.startswith("<"):
        cleaned = f"<{cleaned}"
    if not cleaned.endswith(">"):
        cleaned = f"{cleaned}>"
    return cleaned


def build_rfc_message_id(message_key: str, sender_account: str) -> str:
    """Create a stable RFC 2822 Message-ID persisted before sending."""
    domain = "productivity.local"
    if "@" in sender_account:
        candidate = sender_account.rsplit("@", 1)[1].strip().lower()
        if candidate and not any(c in candidate for c in ("\r", "\n", "<", ">", " ")):
            domain = candidate
    digest = hashlib.sha256(message_key.encode("utf-8")).hexdigest()[:24]
    return f"<p4.{digest}@{domain}>"


def build_plain_text_mime(request: MailSendRequest) -> bytes:
    """Construct a strict plain-text MIME email with fixed recipient and correlation headers."""
    sender = validate_email_address(request.sender_account, field_name="sender")
    recipient = validate_email_address(request.recipient_email, field_name="recipient")
    subject = assert_safe_header_value(request.subject, field_name="subject")
    msg_id = normalize_rfc_message_id(request.rfc_message_id)
    marker = assert_safe_header_value(
        request.correlation_marker, field_name="correlation_marker"
    )
    body = sanitize_body_text(request.body_text)
    if not body:
        raise MailPermanentError("Email body cannot be empty.")

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    msg["Message-ID"] = msg_id
    msg["X-Productivity-Correlation"] = marker
    msg["X-Productivity-Mail-Kind"] = request.mail_kind.value
    msg["X-Productivity-Date"] = request.local_date.isoformat()
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(body, subtype="plain", charset="utf-8")
    return msg.as_bytes()


def _extract_http_error_info(exc: Exception) -> tuple[int | None, list[str], float | None]:
    """Extract (status_code, reason_list, retry_after_seconds) from Google HttpError safely."""
    resp = getattr(exc, "resp", None)
    status: int | None = None
    retry_after: float | None = None
    if resp is not None:
        raw_status = getattr(resp, "status", None)
        if raw_status is None and hasattr(resp, "get"):
            raw_status = resp.get("status")
        if isinstance(raw_status, int):
            status = raw_status
        elif isinstance(raw_status, str) and raw_status.isdigit():
            status = int(raw_status)
        raw_ra = resp.get("retry-after") if hasattr(resp, "get") else None
        if raw_ra is not None:
            try:
                retry_after = max(1.0, float(raw_ra))
            except (TypeError, ValueError):
                retry_after = None

    reasons: list[str] = []
    content = getattr(exc, "content", None)
    if isinstance(content, (bytes, bytearray)):
        try:
            payload = json.loads(content.decode("utf-8", errors="ignore"))
            err = payload.get("error", {}) if isinstance(payload, dict) else {}
            if isinstance(err, dict):
                for item in err.get("errors", []) or []:
                    if isinstance(item, dict) and item.get("reason"):
                        reasons.append(str(item["reason"]))
                if err.get("status"):
                    reasons.append(str(err["status"]))
        except Exception:
            pass
    return status, reasons, retry_after


def _is_network_timeout_or_io(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout, ConnectionError, OSError)):
        return True
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return "timeout" in name or "timed out" in text or "connection" in name


class GmailClient:
    """Thread-confined Gmail REST API client with conservative send/reconcile semantics."""

    transport_mode = "gmail"

    def __init__(
        self,
        settings: AutomationSettings,
        *,
        service_factory: Callable[[Any, float], Any] | None = None,
        credentials_loader: Callable[[AutomationSettings], Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_read_retries: int = 3,
    ):
        self.settings = settings
        self._service_factory = service_factory
        self._credentials_loader = credentials_loader
        self._sleep_fn = sleep_fn
        self._max_read_retries = max_read_retries
        self._thread_local = threading.local()

    def _build_default_service(self, creds: Any, timeout_seconds: float) -> Any:
        import httplib2
        from google_auth_httplib2 import AuthorizedHttp
        from googleapiclient.discovery import build

        authed_http = AuthorizedHttp(creds, http=httplib2.Http(timeout=timeout_seconds))
        return build("gmail", "v1", http=authed_http, cache_discovery=False)

    def _get_service(self) -> Any:
        cached = getattr(self._thread_local, "service", None)
        if cached is not None:
            return cached
        creds = (
            self._credentials_loader(self.settings)
            if self._credentials_loader is not None
            else load_gmail_credentials(self.settings.gmail_token_path)
        )
        factory = self._service_factory or self._build_default_service
        service = factory(creds, self.settings.network_timeout_seconds)
        self._thread_local.service = service
        return service

    def _reset_thread_service(self) -> None:
        if hasattr(self._thread_local, "service"):
            delattr(self._thread_local, "service")

    def _execute_safe_read(self, call_fn: Callable[[Any], Any], *, op_name: str) -> Any:
        """Execute read-only Gmail call with bounded exponential backoff + jitter / Retry-After."""
        for attempt in range(self._max_read_retries + 1):
            service = self._get_service()
            try:
                return call_fn(service)
            except MailAuthError:
                raise
            except Exception as exc:
                if "RefreshError" in type(exc).__name__:
                    self._reset_thread_service()
                    raise MailAuthError(
                        "Gmail OAuth token refresh failed. Re-run: python -m integrations.gmail_auth setup"
                    ) from exc

                status, reasons, retry_after = _extract_http_error_info(exc)
                if status in (401, 403):
                    self._reset_thread_service()
                    raise MailAuthError(
                        "Gmail authorization failed for read operation.",
                        details={"status": status, "reasons": reasons[:3]},
                    ) from exc

                retryable = (
                    status == 429
                    or (status is not None and 500 <= status < 600)
                    or _is_network_timeout_or_io(exc)
                )
                if retryable and attempt < self._max_read_retries:
                    delay = (
                        retry_after
                        if retry_after is not None
                        else min(30.0, (1.0 * (2**attempt)) + random.uniform(0.0, 0.5))
                    )
                    log_event(
                        _LOGGER,
                        "gmail_read_retry",
                        op_name=op_name,
                        attempt=attempt + 1,
                        status=status,
                    )
                    self._sleep_fn(delay)
                    continue

                if status == 429:
                    raise MailTransientError(
                        f"Gmail rate limit reached during {op_name}.",
                        retry_after_seconds=retry_after,
                    ) from exc
                if retryable:
                    raise MailTransientError(
                        f"Temporary Gmail read failure during {op_name}."
                    ) from exc
                raise MailPermanentError(
                    f"Gmail read error during {op_name} (status={status})."
                ) from exc

    def validate_account(self, expected_email: str) -> str:
        """Verify authenticated Gmail profile matches expected_email; fail closed on mismatch."""
        expected_norm = validate_email_address(expected_email, field_name="expected_email")
        profile = self._execute_safe_read(
            lambda svc: svc.users().getProfile(userId="me").execute(),
            op_name="getProfile",
        )
        actual_raw = str((profile or {}).get("emailAddress", ""))
        try:
            actual_norm = validate_email_address(actual_raw, field_name="gmail_profile")
        except ValueError as exc:
            raise MailAuthError(
                "Authenticated Gmail profile did not return a valid email address."
            ) from exc

        if actual_norm != expected_norm:
            raise MailAuthError(
                f"Configured Gmail account ({expected_norm}) does not match "
                f"authenticated mailbox ({actual_norm}).",
                details={"expected": expected_norm, "actual": actual_norm},
            )
        return actual_norm

    def send_message(self, request: MailSendRequest) -> MailSendResult:
        """Send one plain-text MIME message via Gmail API without blind POST retries."""
        raw_bytes = build_plain_text_mime(request)
        encoded = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
        service = self._get_service()

        try:
            response = (
                service.users()
                .messages()
                .send(userId="me", body={"raw": encoded})
                .execute()
            )
        except MailAuthError:
            raise
        except Exception as exc:
            if "RefreshError" in type(exc).__name__:
                self._reset_thread_service()
                raise MailAuthError(
                    "Gmail OAuth token refresh failed. Re-run: python -m integrations.gmail_auth setup"
                ) from exc

            status, reasons, retry_after = _extract_http_error_info(exc)
            if status in (401, 403):
                self._reset_thread_service()
                raise MailAuthError(
                    "Gmail authorization rejected send request. Re-run: python -m integrations.gmail_auth setup",
                    details={"status": status, "reasons": reasons[:3]},
                ) from exc

            if status == 429:
                raise MailTransientError(
                    "Gmail API rate limit reached before send acceptance.",
                    retry_after_seconds=retry_after,
                    details={"status": status, "reasons": reasons[:3]},
                ) from exc

            if status is not None and 400 <= status < 500:
                raise MailPermanentError(
                    f"Gmail rejected message send permanently (HTTP {status}).",
                    details={"status": status, "reasons": reasons[:3]},
                ) from exc

            if (status is not None and status >= 500) or _is_network_timeout_or_io(exc):
                # Timeout or 5xx on POST may have succeeded server-side: never blind-resend!
                raise MailSendUncertainError(
                    "Gmail send outcome is uncertain due to timeout or 5xx response.",
                    details={"status": status, "error_type": type(exc).__name__},
                ) from exc

            raise MailSendUncertainError(
                "Gmail send failed with uncertain transport outcome.",
                details={"error_type": type(exc).__name__},
            ) from exc

        msg_id = str((response or {}).get("id", "")).strip()
        thread_id = str((response or {}).get("threadId", "")).strip()
        if not msg_id or not thread_id:
            raise MailSendUncertainError(
                "Gmail send response was missing provider message/thread ID."
            )

        return MailSendResult(
            provider_message_id=msg_id,
            provider_thread_id=thread_id,
            rfc_message_id=normalize_rfc_message_id(request.rfc_message_id),
            sent_at_utc=datetime.now(timezone.utc),
        )

    def find_sent_by_rfc_message_id(
        self,
        rfc_message_id: str,
        *,
        expected_sender: str,
        expected_recipient: str,
    ) -> SentMailLookupResult | None:
        """Search Sent mail by RFC Message-ID and verify exact headers/sender/recipient."""
        norm_mid = normalize_rfc_message_id(rfc_message_id)
        bare_mid = norm_mid.strip("<>")
        exp_sender = validate_email_address(expected_sender, field_name="expected_sender")
        exp_recipient = validate_email_address(
            expected_recipient, field_name="expected_recipient"
        )

        page_token: str | None = None
        candidates: list[str] = []
        for _ in range(3):  # bounded pagination
            kwargs: dict[str, Any] = {
                "userId": "me",
                "q": f"in:sent rfc822msgid:{bare_mid}",
                "maxResults": 10,
            }
            if page_token:
                kwargs["pageToken"] = page_token
            listing = self._execute_safe_read(
                lambda svc, kw=kwargs: svc.users().messages().list(**kw).execute(),
                op_name="messages.list",
            )
            for item in (listing or {}).get("messages", []) or []:
                mid = str(item.get("id", "")).strip()
                if mid:
                    candidates.append(mid)
            page_token = (listing or {}).get("nextPageToken")
            if not page_token:
                break

        for provider_id in candidates:
            meta = self._execute_safe_read(
                lambda svc, pid=provider_id: svc.users()
                .messages()
                .get(
                    userId="me",
                    id=pid,
                    format="metadata",
                    metadataHeaders=["Message-ID", "From", "To", "Subject"],
                )
                .execute(),
                op_name="messages.get",
            )
            headers = {
                str(h.get("name", "")).lower(): str(h.get("value", ""))
                for h in ((meta or {}).get("payload", {}) or {}).get("headers", []) or []
            }
            actual_mid = headers.get("message-id", "").strip()
            if not actual_mid:
                continue
            try:
                if normalize_rfc_message_id(actual_mid).lower() != norm_mid.lower():
                    continue
            except MailPermanentError:
                continue

            _, from_addr = parseaddr(headers.get("from", ""))
            _, to_addr = parseaddr(headers.get("to", ""))
            if from_addr.strip().lower() != exp_sender:
                continue
            if to_addr.strip().lower() != exp_recipient:
                continue

            internal_ms = (meta or {}).get("internalDate")
            sent_dt: datetime | None = None
            if internal_ms is not None:
                try:
                    sent_dt = datetime.fromtimestamp(
                        int(internal_ms) / 1000.0, tz=timezone.utc
                    )
                except (TypeError, ValueError):
                    sent_dt = None

            return SentMailLookupResult(
                provider_message_id=str(meta.get("id", provider_id)),
                provider_thread_id=str(meta.get("threadId", "")),
                rfc_message_id=norm_mid,
                sender_account=exp_sender,
                recipient_email=exp_recipient,
                sent_at_utc=sent_dt,
            )

        return None

    def get_thread(
        self,
        thread_id: str,
        *,
        payload_format: str = "full",
    ) -> dict[str, Any]:
        """Retrieve a known outgoing thread (never arbitrary inbox scan)."""
        cleaned = assert_safe_header_value(thread_id, field_name="thread_id")
        fmt = payload_format if payload_format in {"full", "metadata", "minimal"} else "full"
        return self._execute_safe_read(
            lambda svc: svc.users()
            .threads()
            .get(userId="me", id=cleaned, format=fmt)
            .execute(),
            op_name="threads.get",
        )
