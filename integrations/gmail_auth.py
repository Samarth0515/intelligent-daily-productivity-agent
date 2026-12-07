"""Desktop OAuth setup, credential loading, and locked atomic token refresh for Gmail."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from config import AutomationSettings, validate_email_address
from core.errors import MailAuthError
from core.logging_utils import get_logger, log_event

_LOGGER = get_logger("productivity_agent.gmail_auth")

# Minimal scopes required for sending reminders and reading/reconciling known sent/reply threads.
GMAIL_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
)

_THREAD_LOCK = threading.Lock()


@contextmanager
def _token_process_lock(token_path: Path, timeout_seconds: float = 10.0) -> Iterator[None]:
    """Serialize token refreshes across threads and local worker/app processes."""
    lock_path = token_path.with_name(f"{token_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _THREAD_LOCK:
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise MailAuthError(
                        "Timed out waiting for Gmail token refresh lock."
                    )
                time.sleep(0.05)
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
            yield
        finally:
            try:
                os.close(fd)
            finally:
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass


def _apply_restrictive_permissions(path: Path) -> None:
    """Apply owner-only POSIX permissions where supported (Windows relies on user ACLs)."""
    if os.name != "nt":
        os.chmod(path, 0o600)


def atomic_write_token_file(token_path: Path, token_json: str) -> None:
    """Atomically persist serialized OAuth credentials without exposing partial writes."""
    token_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{token_path.name}.",
        suffix=".tmp",
        dir=str(token_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token_json)
            handle.flush()
            os.fsync(handle.fileno())
        _apply_restrictive_permissions(tmp_path)
        os.replace(tmp_path, token_path)
        _apply_restrictive_permissions(token_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def verify_granted_scopes(
    creds: Any,
    required_scopes: tuple[str, ...] = GMAIL_SCOPES,
    *,
    recorded_scopes: list[str] | None = None,
) -> None:
    """Fail closed if the credential token lacks required Gmail scopes."""
    granted = set(
        recorded_scopes
        if recorded_scopes is not None
        else (getattr(creds, "scopes", None) or ())
    )
    if not granted:
        raise MailAuthError(
            "Gmail OAuth token has no recorded scopes. Re-run: python -m integrations.gmail_auth setup"
        )
    missing = [scope for scope in required_scopes if scope not in granted]
    if missing:
        raise MailAuthError(
            "Gmail OAuth token is missing required minimal scopes. "
            "Re-run: python -m integrations.gmail_auth setup",
            details={"missing_count": len(missing)},
        )


def _read_scopes_from_token_file(token_path: Path) -> list[str] | None:
    try:
        raw = json.loads(token_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise MailAuthError(
            "Gmail token file is unreadable or malformed. Re-run: python -m integrations.gmail_auth setup"
        ) from exc
    scopes = raw.get("scopes")
    if isinstance(scopes, list):
        return [str(s) for s in scopes]
    scope_str = raw.get("scope")
    if isinstance(scope_str, str) and scope_str.strip():
        return scope_str.split()
    return None


def load_gmail_credentials(
    token_path: Path,
    *,
    scopes: tuple[str, ...] = GMAIL_SCOPES,
    auto_refresh: bool = True,
    request_factory: Callable[[], Any] | None = None,
) -> Any:
    """Load OAuth credentials from token_path, refreshing safely under lock if expired."""
    if not token_path.exists():
        raise MailAuthError(
            "Gmail OAuth token not found. Run: python -m integrations.gmail_auth setup"
        )

    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    recorded_scopes = _read_scopes_from_token_file(token_path)
    try:
        creds = Credentials.from_authorized_user_file(str(token_path))
    except Exception as exc:
        raise MailAuthError(
            "Failed to parse Gmail OAuth token. Re-run: python -m integrations.gmail_auth setup"
        ) from exc

    if recorded_scopes is not None:
        verify_granted_scopes(creds, scopes, recorded_scopes=recorded_scopes)
    else:
        verify_granted_scopes(creds, scopes)

    if creds.valid:
        return creds

    if not auto_refresh:
        raise MailAuthError(
            "Gmail OAuth access token is expired. Re-run: python -m integrations.gmail_auth setup"
        )

    if not getattr(creds, "refresh_token", None):
        raise MailAuthError(
            "Gmail OAuth token has no refresh token. Re-run: python -m integrations.gmail_auth setup"
        )

    with _token_process_lock(token_path):
        # Re-read in case another process already refreshed the token
        refreshed_from_disk = Credentials.from_authorized_user_file(str(token_path))
        disk_scopes = _read_scopes_from_token_file(token_path)
        verify_granted_scopes(
            refreshed_from_disk,
            scopes,
            recorded_scopes=disk_scopes,
        )
        if refreshed_from_disk.valid:
            return refreshed_from_disk

        try:
            req = request_factory() if request_factory is not None else Request()
            refreshed_from_disk.refresh(req)
        except RefreshError as exc:
            log_event(_LOGGER, "gmail_token_refresh_failed", code="MAIL_AUTH_REQUIRED")
            raise MailAuthError(
                "Gmail OAuth refresh failed (token expired or revoked). "
                "Run: python -m integrations.gmail_auth setup"
            ) from exc
        except Exception as exc:
            log_event(
                _LOGGER,
                "gmail_token_refresh_error",
                error_type=type(exc).__name__,
            )
            raise MailAuthError(
                "Could not refresh Gmail OAuth token. Run: python -m integrations.gmail_auth setup"
            ) from exc

        atomic_write_token_file(token_path, refreshed_from_disk.to_json())
        log_event(_LOGGER, "gmail_token_refreshed")
        return refreshed_from_disk


def run_interactive_oauth_setup(
    credentials_path: Path,
    token_path: Path,
    *,
    expected_account: str = "",
) -> str:
    """Explicit user-invoked local loopback desktop OAuth authorization flow."""
    if not credentials_path.exists():
        raise MailAuthError(
            f"Gmail client credentials file not found at {credentials_path}. "
            "Download a Desktop App OAuth client JSON from Google Cloud Console first."
        )

    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    flow = InstalledAppFlow.from_client_secrets_file(
        str(credentials_path),
        scopes=list(GMAIL_SCOPES),
    )
    creds = flow.run_local_server(
        host="localhost",
        port=0,
        access_type="offline",
        prompt="consent",
    )
    verify_granted_scopes(creds, GMAIL_SCOPES)

    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    profile = service.users().getProfile(userId="me").execute()
    authenticated_email = validate_email_address(
        str(profile.get("emailAddress", "")),
        field_name="authenticated Gmail profile",
    )

    if expected_account:
        normalized_expected = validate_email_address(
            expected_account, field_name="GMAIL_ACCOUNT"
        )
        if authenticated_email != normalized_expected:
            raise MailAuthError(
                f"Authorized Gmail account ({authenticated_email}) does not match "
                f"configured GMAIL_ACCOUNT ({normalized_expected}). Token was not saved."
            )

    atomic_write_token_file(token_path, creds.to_json())
    log_event(_LOGGER, "gmail_oauth_setup_complete")
    return authenticated_email


def check_gmail_auth_status(settings: AutomationSettings) -> dict[str, Any]:
    """Non-interactive credential and profile readiness check."""
    if not settings.gmail_credentials_path.exists():
        return {
            "ready": False,
            "code": "MAIL_AUTH_REQUIRED",
            "message": f"Missing client credentials file: {settings.gmail_credentials_path}",
        }
    if not settings.gmail_token_path.exists():
        return {
            "ready": False,
            "code": "MAIL_AUTH_REQUIRED",
            "message": "Token file not found. Run: python -m integrations.gmail_auth setup",
        }
    try:
        creds = load_gmail_credentials(settings.gmail_token_path)
    except MailAuthError as exc:
        return {"ready": False, "code": exc.code.value, "message": exc.message}

    return {
        "ready": True,
        "code": "OK",
        "message": "Gmail OAuth credentials loaded and scopes verified.",
        "expires_at": creds.expiry.isoformat() if getattr(creds, "expiry", None) else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m integrations.gmail_auth",
        description="Local desktop OAuth setup and status check for Gmail reminders.",
    )
    parser.add_argument(
        "action",
        choices=["setup", "check"],
        help="'setup' opens local browser OAuth consent; 'check' verifies token status.",
    )
    parser.add_argument("--credentials", type=Path, default=None)
    parser.add_argument("--token", type=Path, default=None)
    parser.add_argument("--account", type=str, default="")
    args = parser.parse_args(argv)

    settings = AutomationSettings.from_env()
    cred_path = args.credentials or settings.gmail_credentials_path
    token_path = args.token or settings.gmail_token_path
    expected = (args.account or settings.gmail_account).strip()

    if args.action == "check":
        status = check_gmail_auth_status(
            AutomationSettings(
                database_path=settings.database_path,
                timezone_name=settings.timezone_name,
                automation_enabled=settings.automation_enabled,
                mail_transport=settings.mail_transport,
                gmail_credentials_path=cred_path,
                gmail_token_path=token_path,
                gmail_account=expected,
                recipient_email=settings.recipient_email,
            )
        )
        print(f"[{status['code']}] {status['message']}")
        return 0 if status["ready"] else 1

    try:
        email = run_interactive_oauth_setup(
            cred_path,
            token_path,
            expected_account=expected,
        )
        print(f"Gmail OAuth authorization saved for {email} -> {token_path}")
        return 0
    except Exception as exc:
        print(f"Gmail OAuth setup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
