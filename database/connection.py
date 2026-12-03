"""SQLite connection management, transaction contexts, WAL setup, and backup helper."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from config import get_database_path
from core.errors import DatabaseBusyError
from database.migrations import run_migrations
from utils.clock import Clock, SystemClock

_INIT_LOCK = threading.Lock()


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _open_raw_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    resolved = get_database_path(db_path)
    if str(resolved) != ":memory:":
        resolved.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        str(resolved),
        timeout=10.0,
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
    except sqlite3.OperationalError as exc:
        connection.close()
        if _is_busy_error(exc):
            raise DatabaseBusyError() from exc
        raise
    return connection


@contextmanager
def get_connection(
    db_path: Path | str | None = None,
    *,
    write: bool | None = None,
) -> Iterator[sqlite3.Connection]:
    """Yield a configured SQLite connection with explicit commit/rollback/close."""
    connection = _open_raw_connection(db_path)
    began_here = False
    try:
        if write is True:
            connection.execute("BEGIN IMMEDIATE")
            began_here = True
        elif write is False:
            connection.execute("BEGIN")
            began_here = True

        yield connection

        if connection.in_transaction:
            if write is False:
                connection.rollback()
            else:
                connection.commit()
    except sqlite3.OperationalError as exc:
        if connection.in_transaction:
            connection.rollback()
        if _is_busy_error(exc):
            raise DatabaseBusyError() from exc
        raise
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        if began_here and connection.in_transaction:
            connection.rollback()
        connection.close()


@contextmanager
def read_connection(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """Explicit read-only transaction context."""
    with get_connection(db_path, write=False) as conn:
        yield conn


@contextmanager
def write_connection(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """Explicit BEGIN IMMEDIATE write transaction context."""
    with get_connection(db_path, write=True) as conn:
        yield conn


def initialize_database(
    db_path: Path | str | None = None,
    *,
    clock: Clock | None = None,
) -> int:
    """Initialize SQLite WAL mode and apply idempotent schema migrations."""
    resolved = get_database_path(db_path)
    effective_clock = clock or SystemClock()

    with _INIT_LOCK:
        connection = _open_raw_connection(resolved)
        try:
            if str(resolved) != ":memory:":
                connection.execute("PRAGMA journal_mode = WAL")
            return run_migrations(connection, clock=effective_clock)
        except sqlite3.OperationalError as exc:
            if connection.in_transaction:
                connection.rollback()
            if _is_busy_error(exc):
                raise DatabaseBusyError() from exc
            raise
        finally:
            connection.close()


def backup_database(source_path: Path | str, destination_path: Path | str) -> Path:
    """Create a consistent online backup using SQLite's backup API (safe with WAL)."""
    src = Path(source_path)
    dst = Path(destination_path)
    dst.parent.mkdir(parents=True, exist_ok=True)

    src_conn = sqlite3.connect(str(src), timeout=10.0)
    dst_conn = sqlite3.connect(str(dst), timeout=10.0)
    try:
        with dst_conn:
            src_conn.backup(dst_conn)
        return dst
    finally:
        dst_conn.close()
        src_conn.close()
