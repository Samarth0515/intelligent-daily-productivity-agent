"""Defensive MIME/HTML/reply parser and thread/sender correlation for Phase 5."""

from __future__ import annotations

import base64
import hashlib
import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser
from typing import Any

from models.automation import AutomationDay

_QUOTE_BOUNDARY_PATTERNS = (
    re.compile(r"^\s*On .+wrote:\s*$", re.IGNORECASE),
    re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}\s*$", re.IGNORECASE),
    re.compile(r"^\s*-{2,}\s*Forwarded message\s*-{2,}\s*$", re.IGNORECASE),
    re.compile(r"^\s*From:\s+.+$", re.IGNORECASE),
)
_SIGNATURE_RE = re.compile(r"^--\s*$")
_FWD_SUBJECT_RE = re.compile(r"^\s*(fwd?|fw)\s*:", re.IGNORECASE)
_BOUNCE_SENDERS = ("mailer-daemon@", "postmaster@")


class _SafeHTMLTextExtractor(HTMLParser):
    """Pure-stdlib HTML-to-text extractor that ignores links/images/scripts/styles."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered in {"script", "style", "head"}:
            self._skip_depth += 1
        elif lowered in {"br", "p", "div", "li", "tr"} and self._skip_depth == 0:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in {"script", "style", "head"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lowered in {"p", "div", "li", "tr"} and self._skip_depth == 0:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def text(self) -> str:
        raw = html.unescape("".join(self._chunks))
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


@dataclass(frozen=True)
class ParsedReplyMessage:
    provider_message_id: str
    provider_thread_id: str
    internal_date_utc: datetime | None
    sender_email: str
    reply_to_email: str
    recipient_email: str
    subject: str
    rfc_message_id: str
    in_reply_to: str
    references: str
    headers: dict[str, str]
    extracted_text: str
    content_hash: str
    is_app_authored: bool
    reject_code: str | None = None
    reject_detail: str | None = None


def _decode_base64url(data_str: str) -> bytes:
    cleaned = "".join((data_str or "").split())
    if not cleaned:
        return b""
    padding = (-len(cleaned)) % 4
    padded = cleaned + ("=" * padding)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _extract_charset(headers: list[dict[str, Any]] | None) -> str:
    for h in headers or []:
        if str(h.get("name", "")).lower() == "content-type":
            val = str(h.get("value", ""))
            m = re.search(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", val, re.IGNORECASE)
            if m:
                return m.group(1)
    return "utf-8"


def _collect_text_parts(
    payload: dict[str, Any],
    *,
    max_bytes: int,
) -> tuple[list[str], list[str], bool]:
    """Recursively collect decoded text/plain and text/html parts, ignoring attachments."""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    oversize = False

    def _walk(part: dict[str, Any]) -> None:
        nonlocal oversize
        if not isinstance(part, dict):
            return
        mime_type = str(part.get("mimeType", "")).lower().split(";")[0].strip()
        filename = str(part.get("filename", "") or "").strip()
        # Ignore attachments and binary/active parts
        if filename or (
            mime_type
            and not mime_type.startswith("text/")
            and not mime_type.startswith("multipart/")
        ):
            return

        body = part.get("body") or {}
        if isinstance(body, dict) and body.get("attachmentId"):
            return

        if mime_type in {"text/plain", "text/html"}:
            data_str = body.get("data") if isinstance(body, dict) else None
            if isinstance(data_str, str) and data_str.strip():
                raw_bytes = _decode_base64url(data_str)
                if len(raw_bytes) > max_bytes:
                    oversize = True
                    return
                charset = _extract_charset(part.get("headers"))
                try:
                    decoded = raw_bytes.decode(charset, errors="strict")
                except (LookupError, UnicodeDecodeError):
                    decoded = raw_bytes.decode("utf-8", errors="replace")
                if mime_type == "text/plain":
                    plain_parts.append(decoded)
                else:
                    html_parts.append(decoded)

        for sub in part.get("parts") or []:
            _walk(sub)

    _walk(payload)
    return plain_parts, html_parts, oversize


def strip_quoted_and_signature(text: str) -> tuple[str, bool]:
    """Conservatively strip quoted original emails and signatures.

    Returns (clean_reply_text, ambiguous_quote_boundary).
    """
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    kept: list[str] = []
    quote_started = False
    ambiguous = False

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if _SIGNATURE_RE.match(line):
            break
        if any(pat.match(line) for pat in _QUOTE_BOUNDARY_PATTERNS):
            quote_started = True
            break
        if stripped.startswith(">"):
            quote_started = True
            # Check if user put non-quoted response lines AFTER quoted lines (interleaved/ambiguous)
            remaining_non_empty = [
                ln.strip()
                for ln in lines[idx + 1 :]
                if ln.strip() and not ln.strip().startswith(">")
            ]
            if remaining_non_empty:
                ambiguous = True
            break
        # Catch inline quote marker inside a non-empty paragraph
        if "-----original message-----" in stripped.lower():
            ambiguous = True
            break
        kept.append(line)

    cleaned_lines = [ln.rstrip() for ln in kept]
    cleaned = "\n".join(cleaned_lines).strip()
    # Strip control characters except newline/tab
    cleaned = "".join(
        ch for ch in cleaned if ch == "\n" or ch == "\t" or ord(ch) >= 32
    ).strip()

    if quote_started and not cleaned:
        ambiguous = True

    return cleaned, ambiguous


def normalize_reply_hash(text: str) -> str:
    collapsed = " ".join((text or "").lower().split())
    return hashlib.sha256(collapsed.encode("utf-8")).hexdigest()


def parse_gmail_thread_message(
    raw_msg: dict[str, Any],
    *,
    known_outbox_provider_ids: set[str],
    known_outbox_rfc_ids: set[str],
    max_inbound_bytes: int = 16384,
    max_inbound_chars: int = 4000,
) -> ParsedReplyMessage:
    """Parse a Gmail thread message defensively without trusting Date or active MIME parts."""
    provider_msg_id = str(raw_msg.get("id", "")).strip()
    provider_thread_id = str(raw_msg.get("threadId", "")).strip()
    payload = raw_msg.get("payload")

    headers_map: dict[str, str] = {}
    if isinstance(payload, dict):
        for h in payload.get("headers") or []:
            if isinstance(h, dict) and h.get("name"):
                headers_map[str(h["name"]).strip().lower()] = str(h.get("value", "")).strip()

    rfc_msg_id = headers_map.get("message-id", "").strip().lower()
    in_reply_to = headers_map.get("in-reply-to", "").strip().lower()
    references = headers_map.get("references", "").strip().lower()
    subject = headers_map.get("subject", "").strip()

    # Authoritative provider receipt timestamp from Gmail internalDate (ms since epoch)
    internal_dt: datetime | None = None
    raw_internal = raw_msg.get("internalDate")
    if raw_internal is not None:
        try:
            internal_dt = datetime.fromtimestamp(
                int(str(raw_internal)) / 1000.0, tz=timezone.utc
            )
        except (TypeError, ValueError, OverflowError):
            internal_dt = None

    from_addrs = [
        addr.strip().lower()
        for _, addr in getaddresses([headers_map.get("from", "")])
        if addr.strip()
    ]
    sender_email = from_addrs[0] if len(from_addrs) == 1 else ""
    _, rt_addr = parseaddr(headers_map.get("reply-to", ""))
    reply_to_email = rt_addr.strip().lower()
    _, to_addr = parseaddr(headers_map.get("to", ""))
    recipient_email = to_addr.strip().lower()

    # Check app-authored outbound exclusion (provider ID, RFC Message-ID, app header)
    is_app_authored = (
        (bool(provider_msg_id) and provider_msg_id in known_outbox_provider_ids)
        or (bool(rfc_msg_id) and rfc_msg_id in known_outbox_rfc_ids)
        or ("x-productivity-mail-kind" in headers_map)
    )

    if is_app_authored:
        return ParsedReplyMessage(
            provider_message_id=provider_msg_id,
            provider_thread_id=provider_thread_id,
            internal_date_utc=internal_dt,
            sender_email=sender_email or "app@local",
            reply_to_email=reply_to_email,
            recipient_email=recipient_email,
            subject=subject,
            rfc_message_id=rfc_msg_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers_map,
            extracted_text="",
            content_hash=normalize_reply_hash(""),
            is_app_authored=True,
        )

    if not provider_msg_id or not provider_thread_id or internal_dt is None:
        return ParsedReplyMessage(
            provider_message_id=provider_msg_id or "missing-id",
            provider_thread_id=provider_thread_id or "missing-thread",
            internal_date_utc=internal_dt,
            sender_email=sender_email or "unknown@invalid",
            reply_to_email=reply_to_email,
            recipient_email=recipient_email,
            subject=subject,
            rfc_message_id=rfc_msg_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers_map,
            extracted_text="",
            content_hash=normalize_reply_hash(""),
            is_app_authored=False,
            reject_code="MALFORMED_MESSAGE",
            reject_detail="Missing provider message/thread ID or internalDate.",
        )

    if len(from_addrs) != 1 or "@" not in sender_email:
        return ParsedReplyMessage(
            provider_message_id=provider_msg_id,
            provider_thread_id=provider_thread_id,
            internal_date_utc=internal_dt,
            sender_email=sender_email or "unknown@invalid",
            reply_to_email=reply_to_email,
            recipient_email=recipient_email,
            subject=subject,
            rfc_message_id=rfc_msg_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers_map,
            extracted_text="",
            content_hash=normalize_reply_hash(""),
            is_app_authored=False,
            reject_code="INVALID_SENDER",
            reject_detail="Message must contain exactly one valid From address.",
        )

    if not isinstance(payload, dict):
        return ParsedReplyMessage(
            provider_message_id=provider_msg_id,
            provider_thread_id=provider_thread_id,
            internal_date_utc=internal_dt,
            sender_email=sender_email,
            reply_to_email=reply_to_email,
            recipient_email=recipient_email,
            subject=subject,
            rfc_message_id=rfc_msg_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers_map,
            extracted_text="",
            content_hash=normalize_reply_hash(""),
            is_app_authored=False,
            reject_code="MALFORMED_MIME",
            reject_detail="Missing MIME payload.",
        )

    try:
        plain_parts, html_parts, oversize = _collect_text_parts(
            payload, max_bytes=max_inbound_bytes
        )
    except Exception:
        return ParsedReplyMessage(
            provider_message_id=provider_msg_id,
            provider_thread_id=provider_thread_id,
            internal_date_utc=internal_dt,
            sender_email=sender_email,
            reply_to_email=reply_to_email,
            recipient_email=recipient_email,
            subject=subject,
            rfc_message_id=rfc_msg_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers_map,
            extracted_text="",
            content_hash=normalize_reply_hash(""),
            is_app_authored=False,
            reject_code="MALFORMED_MIME",
            reject_detail="Could not decode MIME payload safely.",
        )

    if oversize:
        return ParsedReplyMessage(
            provider_message_id=provider_msg_id,
            provider_thread_id=provider_thread_id,
            internal_date_utc=internal_dt,
            sender_email=sender_email,
            reply_to_email=reply_to_email,
            recipient_email=recipient_email,
            subject=subject,
            rfc_message_id=rfc_msg_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers_map,
            extracted_text="",
            content_hash=normalize_reply_hash(""),
            is_app_authored=False,
            reject_code="OVERSIZE_MESSAGE",
            reject_detail="Inbound message exceeded maximum allowed size.",
        )

    if plain_parts:
        raw_text = "\n".join(plain_parts)
    elif html_parts:
        extractor = _SafeHTMLTextExtractor()
        extractor.feed("\n".join(html_parts))
        extractor.close()
        raw_text = extractor.text()
    else:
        return ParsedReplyMessage(
            provider_message_id=provider_msg_id,
            provider_thread_id=provider_thread_id,
            internal_date_utc=internal_dt,
            sender_email=sender_email,
            reply_to_email=reply_to_email,
            recipient_email=recipient_email,
            subject=subject,
            rfc_message_id=rfc_msg_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers_map,
            extracted_text="",
            content_hash=normalize_reply_hash(""),
            is_app_authored=False,
            reject_code="EMPTY_BODY",
            reject_detail="No readable text/plain or text/html body part found.",
        )

    cleaned_text, ambiguous_quote = strip_quoted_and_signature(raw_text)
    if len(cleaned_text) > max_inbound_chars:
        return ParsedReplyMessage(
            provider_message_id=provider_msg_id,
            provider_thread_id=provider_thread_id,
            internal_date_utc=internal_dt,
            sender_email=sender_email,
            reply_to_email=reply_to_email,
            recipient_email=recipient_email,
            subject=subject,
            rfc_message_id=rfc_msg_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers_map,
            extracted_text="",
            content_hash=normalize_reply_hash(cleaned_text[:max_inbound_chars]),
            is_app_authored=False,
            reject_code="OVERSIZE_MESSAGE",
            reject_detail="Extracted reply text exceeded safe character limit.",
        )

    if ambiguous_quote:
        return ParsedReplyMessage(
            provider_message_id=provider_msg_id,
            provider_thread_id=provider_thread_id,
            internal_date_utc=internal_dt,
            sender_email=sender_email,
            reply_to_email=reply_to_email,
            recipient_email=recipient_email,
            subject=subject,
            rfc_message_id=rfc_msg_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers_map,
            extracted_text="",
            content_hash=normalize_reply_hash(cleaned_text),
            is_app_authored=False,
            reject_code="AMBIGUOUS_QUOTE_BOUNDARY",
            reject_detail="Reply quote boundary could not be separated safely.",
        )

    if not cleaned_text:
        return ParsedReplyMessage(
            provider_message_id=provider_msg_id,
            provider_thread_id=provider_thread_id,
            internal_date_utc=internal_dt,
            sender_email=sender_email,
            reply_to_email=reply_to_email,
            recipient_email=recipient_email,
            subject=subject,
            rfc_message_id=rfc_msg_id,
            in_reply_to=in_reply_to,
            references=references,
            headers=headers_map,
            extracted_text="",
            content_hash=normalize_reply_hash(""),
            is_app_authored=False,
            reject_code="EMPTY_BODY",
            reject_detail="Reply contained no non-quoted text.",
        )

    return ParsedReplyMessage(
        provider_message_id=provider_msg_id,
        provider_thread_id=provider_thread_id,
        internal_date_utc=internal_dt,
        sender_email=sender_email,
        reply_to_email=reply_to_email,
        recipient_email=recipient_email,
        subject=subject,
        rfc_message_id=rfc_msg_id,
        in_reply_to=in_reply_to,
        references=references,
        headers=headers_map,
        extracted_text=cleaned_text,
        content_hash=normalize_reply_hash(cleaned_text),
        is_app_authored=False,
    )


def validate_correlation_and_eligibility(
    parsed: ParsedReplyMessage,
    *,
    day: AutomationDay,
    known_thread_id: str,
    known_outbox_rfc_ids: set[str],
    mailbox_account: str,
) -> tuple[bool, str, str]:
    """Validate sender, auto-reply/forward rules, thread/header correlation, and time window.

    Returns (is_eligible, state_if_ineligible ['rejected'|'late'|'ambiguous'], reason_code).
    """
    if parsed.reject_code is not None:
        if parsed.reject_code == "AMBIGUOUS_QUOTE_BOUNDARY":
            return False, "ambiguous", parsed.reject_code
        return False, "rejected", parsed.reject_code

    # 1. Auto-reply / bounce / forward rejection before model call
    auto_sub = parsed.headers.get("auto-submitted", "").strip().lower()
    if auto_sub and auto_sub != "no":
        return False, "rejected", "AUTO_REPLY_REJECTED"
    prec = parsed.headers.get("precedence", "").strip().lower()
    if prec in {"bulk", "junk", "list", "auto_reply"}:
        return False, "rejected", "AUTO_REPLY_REJECTED"
    if "x-autoreply" in parsed.headers or "x-autorespond" in parsed.headers:
        return False, "rejected", "AUTO_REPLY_REJECTED"
    if any(parsed.sender_email.startswith(prefix) for prefix in _BOUNCE_SENDERS):
        return False, "rejected", "AUTO_REPLY_REJECTED"
    if _FWD_SUBJECT_RE.match(parsed.subject):
        return False, "rejected", "FORWARD_REJECTED"

    # 2. Thread and reply-header / marker correlation
    if parsed.provider_thread_id != known_thread_id:
        return False, "rejected", "UNKNOWN_THREAD"

    header_chain_ok = (
        (bool(parsed.in_reply_to) and parsed.in_reply_to in known_outbox_rfc_ids)
        or any(ref in known_outbox_rfc_ids for ref in parsed.references.split())
    )
    marker_ok = day.correlation_marker.lower() in (
        parsed.subject.lower() + "\n" + parsed.extracted_text.lower()
    )
    if not (header_chain_ok or marker_ok):
        # In Gmail threads, standard web replies sometimes omit In-Reply-To in synthetic mocks,
        # but require either reply-header chain OR correlation marker in thread subject/body.
        return False, "rejected", "MISSING_CORRELATION"

    # 3. Authenticated mailbox and fixed sender/recipient check
    if mailbox_account.strip().lower() != day.sender_account.strip().lower():
        return False, "rejected", "MAILBOX_MISMATCH"
    if parsed.sender_email != day.recipient_email.strip().lower():
        return False, "rejected", "UNAUTHORIZED_SENDER"
    if parsed.reply_to_email and parsed.reply_to_email != parsed.sender_email:
        return False, "rejected", "MISMATCHED_REPLY_TO"

    # 4. Feature level & admission window check (provider internalDate strictly < cutoff)
    if day.feature_level < 5:
        return False, "rejected", "FEATURE_LEVEL_INELIGIBLE"
    if parsed.internal_date_utc is None:
        return False, "rejected", "MISSING_INTERNAL_DATE"
    if parsed.internal_date_utc < day.activated_at:
        return False, "rejected", "BEFORE_ACTIVATION"
    if day.frozen_at is not None or parsed.internal_date_utc >= day.cutoff_utc:
        return False, "late", "FEEDBACK_CUTOFF"

    return True, "", "OK"
