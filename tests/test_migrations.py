"""Versioned SQLite migration tests (v0 -> v1, legacy draft handling, idempotency, rollback)."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, time, timezone

import pytest

from core.errors import LegacyDraftError
from database.connection import initialize_database
from models.schedule import PreferredSlot, Schedule, ScheduleStatus, ScheduledTask
from repositories.planning_repository import PlanningRepository
from repositories.schedule_repository import ScheduleRepository
from repositories.task_repository import TaskRepository


def _create_v0_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            duration_minutes INTEGER NOT NULL,
            task_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            feedback TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE schedules (
            id TEXT PRIMARY KEY,
            schedule_date TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL,
            schedule_json TEXT NOT NULL
        )
    """)
    for op, ref in [("INSERT", "NEW"), ("UPDATE", "OLD"), ("DELETE", "OLD")]:
        conn.execute(f"""
            CREATE TRIGGER lock_tasks_{op.lower()}
            BEFORE {op} ON tasks
            WHEN EXISTS (
                SELECT 1 FROM schedules
                WHERE schedule_date = {ref}.task_date
                AND status IN ('confirmed', 'ended')
            )
            BEGIN
                SELECT RAISE(ABORT, 'Schedule is locked for this day.');
            END
        """)
        conn.execute(f"""
            CREATE TRIGGER invalidate_draft_{op.lower()}
            AFTER {op} ON tasks
            BEGIN
                DELETE FROM schedules
                WHERE schedule_date = {ref}.task_date
                AND status = 'draft';
            END
        """)
    conn.commit()


def test_v0_to_v1_migration_preserves_confirmed_and_flags_legacy_draft(tmp_path, fixed_clock):
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_file))
    _create_v0_schema(conn)

    now_iso = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("t-conf", "Old Confirmed Task", 60, "2026-12-02", "completed", None, now_iso, now_iso),
    )
    confirmed_sched = Schedule(
        id="sched-conf",
        schedule_date=date(2026, 12, 2),
        start_time=time(9, 0),
        end_time=time(17, 0),
        status=ScheduleStatus.CONFIRMED,
        tasks=[
            ScheduledTask(
                task_id="t-conf",
                task_name="Old Confirmed Task",
                start_time=time(9, 0),
                end_time=time(10, 0),
                duration_minutes=60,
            )
        ],
        confirmed_at=datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc),
    )
    confirmed_json = confirmed_sched.model_dump_json(exclude={"legacy_unverified"})
    conn.execute(
        "INSERT INTO schedules VALUES (?, ?, ?, ?)",
        ("sched-conf", "2026-12-02", "confirmed", confirmed_json),
    )

    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("t-draft", "Class at 2pm", 180, "2026-12-03", "pending", None, now_iso, now_iso),
    )
    legacy_draft = Schedule(
        id="sched-draft",
        schedule_date=date(2026, 12, 3),
        start_time=time(9, 0),
        end_time=time(22, 0),
        status=ScheduleStatus.DRAFT,
        preferred_slots=[PreferredSlot(task_id="t-draft", start_time=time(14, 0))],
        tasks=[
            ScheduledTask(
                task_id="t-draft",
                task_name="Class at 2pm",
                start_time=time(14, 0),
                end_time=time(17, 0),
                duration_minutes=180,
                is_preferred=True,
            )
        ],
    )
    conn.execute(
        "INSERT INTO schedules VALUES (?, ?, ?, ?)",
        ("sched-draft", "2026-12-03", "draft", legacy_draft.model_dump_json(exclude={"legacy_unverified"})),
    )
    conn.commit()
    conn.close()

    # Run migration twice to verify idempotency
    assert initialize_database(db_file, clock=fixed_clock) == 1
    assert initialize_database(db_file, clock=fixed_clock) == 1

    task_repo = TaskRepository(db_file)
    sched_repo = ScheduleRepository(db_file)
    plan_repo = PlanningRepository(db_file)

    # Old confirmed task & schedule JSON preserved identically; preferred_start_time not invented
    migrated_task = task_repo.get_by_id("t-draft")
    assert migrated_task is not None
    assert migrated_task.preferred_start_time is None

    raw_conn = sqlite3.connect(str(db_file))
    raw_json = raw_conn.execute(
        "SELECT schedule_json FROM schedules WHERE id = 'sched-conf'"
    ).fetchone()[0]
    raw_conn.close()
    assert raw_json == confirmed_json

    # Legacy draft flagged unverified and blocked from confirmation, window preserved
    draft = sched_repo.get_by_date(date(2026, 12, 3))
    assert draft is not None
    assert draft.legacy_unverified is True

    window = plan_repo.get_window(date(2026, 12, 3))
    assert window is not None
    assert window.start_time == time(9, 0)
    assert window.end_time == time(22, 0)

    with pytest.raises(LegacyDraftError):
        sched_repo.confirm(date(2026, 12, 3), "sched-draft")


def test_corrupt_legacy_schedule_aborts_migration_cleanly(tmp_path, fixed_clock):
    db_file = tmp_path / "corrupt.db"
    conn = sqlite3.connect(str(db_file))
    _create_v0_schema(conn)
    conn.execute(
        "INSERT INTO schedules VALUES (?, ?, ?, ?)",
        ("bad-id", "2026-12-03", "draft", "{not valid json"),
    )
    conn.commit()
    conn.close()

    with pytest.raises(ValueError, match="Migration aborted"):
        initialize_database(db_file, clock=fixed_clock)

    verify_conn = sqlite3.connect(str(db_file))
    try:
        assert verify_conn.execute("PRAGMA user_version").fetchone()[0] == 0
        cols = {
            r[1]
            for r in verify_conn.execute("PRAGMA table_info(tasks)").fetchall()
        }
        assert "preferred_start_time" not in cols
    finally:
        verify_conn.close()
