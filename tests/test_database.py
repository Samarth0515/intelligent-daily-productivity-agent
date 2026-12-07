"""Database connection, config import safety, path isolation, and WAL tests."""

from __future__ import annotations

import importlib
import sqlite3

import pytest

import config
from database.connection import backup_database, get_connection, initialize_database


def test_config_import_safe_without_groq_key(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "isolated.db"))
    reloaded = importlib.reload(config)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    assert reloaded.get_database_path() == tmp_path / "isolated.db"
    with pytest.raises(ValueError, match="GROQ_API_KEY"):
        reloaded.get_groq_api_key()


def test_database_isolation_wal_and_backup(temp_db_path, fixed_clock, tmp_path):
    version = initialize_database(temp_db_path, clock=fixed_clock)
    assert version == 4
    assert temp_db_path.exists()

    with get_connection(temp_db_path) as conn:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        uv = conn.execute("PRAGMA user_version").fetchone()[0]
        assert journal.lower() == "wal"
        assert fk == 1
        assert uv == 4

    backup_file = tmp_path / "backup" / "prod_backup.db"
    backup_database(temp_db_path, backup_file)
    assert backup_file.exists()
    check_conn = sqlite3.connect(str(backup_file))
    try:
        assert check_conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert check_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        check_conn.close()
