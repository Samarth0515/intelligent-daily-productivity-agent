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

    # Run migration twice to verify idempotency (v0 -> v1 -> v2 -> v3)
    assert initialize_database(db_file, clock=fixed_clock) == 4
    assert initialize_database(db_file, clock=fixed_clock) == 4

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


def _create_v1_populated_db(db_file, clock) -> tuple[str, str]:
    """Create a v1 database manually with confirmed and draft schedules."""
    conn = sqlite3.connect(str(db_file))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("""
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            duration_minutes INTEGER NOT NULL,
            task_date TEXT NOT NULL,
            preferred_start_time TEXT,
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
            schedule_json TEXT NOT NULL,
            legacy_unverified INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE planning_days (
            schedule_date TEXT PRIMARY KEY,
            start_time TEXT,
            end_time TEXT,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE operation_receipts (
            operation_id TEXT PRIMARY KEY,
            operation_type TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            schedule_date TEXT,
            status TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL,
            notes TEXT NOT NULL
        )
    """)
    now_iso = clock.now_utc().isoformat()
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t-hist", "Historical Task", 60, "2026-12-02", "09:00:00", "pending", None, now_iso, now_iso),
    )
    sched = Schedule(
        id="sched-hist",
        schedule_date=date(2026, 12, 2),
        start_time=time(9, 0),
        end_time=time(17, 0),
        status=ScheduleStatus.CONFIRMED,
        preferred_slots=[PreferredSlot(task_id="t-hist", start_time=time(9, 0))],
        tasks=[
            ScheduledTask(
                task_id="t-hist",
                task_name="Historical Task",
                start_time=time(9, 0),
                end_time=time(10, 0),
                duration_minutes=60,
                is_preferred=True,
            )
        ],
        confirmed_at=datetime(2026, 12, 2, 8, 30, tzinfo=timezone.utc),
    )
    conn.execute(
        "INSERT INTO schedules VALUES (?, ?, ?, ?, 0)",
        ("sched-hist", "2026-12-02", "confirmed", sched.model_dump_json(exclude={"legacy_unverified"})),
    )
    conn.execute(
        "INSERT INTO schema_migrations VALUES (1, ?, 'v1 baseline')",
        (now_iso,),
    )
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    return "sched-hist", "t-hist"


def test_v1_to_v2_migration_preserves_history_and_rejects_future_version(tmp_path, fixed_clock):
    db_file = tmp_path / "v1_to_v2.db"
    hist_sched_id, hist_task_id = _create_v1_populated_db(db_file, fixed_clock)

    assert initialize_database(db_file, clock=fixed_clock) == 4
    assert initialize_database(db_file, clock=fixed_clock) == 4

    conn = sqlite3.connect(str(db_file))
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {
            "automation_days",
            "automation_tasks",
            "automation_events",
            "mail_outbox",
            "worker_lease",
            "worker_health",
            "inbound_messages",
            "feedback_events",
            "task_feedback_cursors",
            "automation_preferences",
            "daily_reports",
            "report_versions",
        }.issubset(tables)

        # Historical confirmed schedule is NOT auto-enrolled in automation_days
        assert conn.execute("SELECT COUNT(*) FROM automation_days").fetchone()[0] == 0
        # Confirmed -> ended preserves JSON except status (tampered JSON rejected by v2/v3 trigger)
        raw_json = conn.execute(
            "SELECT schedule_json FROM schedules WHERE id = ?", (hist_sched_id,)
        ).fetchone()[0]
        tampered = raw_json.replace('"confirmed"', '"ended"').replace('"start_time":"09:00:00"', '"start_time":"10:00:00"')
        with pytest.raises(sqlite3.IntegrityError, match="forbidden"):
            conn.execute(
                "UPDATE schedules SET status = 'ended', schedule_json = ? WHERE id = ?",
                (tampered, hist_sched_id),
            )
    finally:
        conn.close()

    # Valid confirmed -> ended via repository succeeds
    sched_repo = ScheduleRepository(db_file)
    ended, already = sched_repo.mark_ended(date(2026, 12, 2), hist_sched_id)
    assert already is False
    assert ended.status == ScheduleStatus.ENDED

    # Reject newer schema version > 4
    conn2 = sqlite3.connect(str(db_file))
    conn2.execute("PRAGMA user_version = 5")
    conn2.commit()
    conn2.close()
    with pytest.raises(ValueError, match="newer than supported"):
        initialize_database(db_file, clock=fixed_clock)


def test_v2_freeze_triggers_block_task_status_and_clearing_freeze(tmp_path, fixed_clock):
    db_file = tmp_path / "freeze_guard.db"
    initialize_database(db_file, clock=fixed_clock)

    task_repo = TaskRepository(db_file)
    sched_repo = ScheduleRepository(db_file)
    from models.task import Task, TaskStatus

    t = Task(
        id="t1",
        name="DSA",
        duration_minutes=60,
        task_date=date(2026, 12, 3),
        created_at=fixed_clock.now_utc(),
        updated_at=fixed_clock.now_utc(),
    )
    task_repo.create(t)
    draft = Schedule(
        id="s1",
        schedule_date=date(2026, 12, 3),
        start_time=time(9, 0),
        end_time=time(18, 0),
        tasks=[
            ScheduledTask(
                task_id="t1",
                task_name="DSA",
                start_time=time(9, 0),
                end_time=time(10, 0),
                duration_minutes=60,
            )
        ],
    )
    from database.connection import write_connection
    with write_connection(db_file) as conn:
        sched_repo.save_draft(draft, conn)
        sched_repo.confirm(date(2026, 12, 3), "s1", confirmed_at=fixed_clock.now_utc(), connection=conn)
        conn.execute(
            """
            INSERT INTO automation_days VALUES (
                's1', '2026-12-03', 'Asia/Kolkata',
                '2026-12-03T03:00:00.000000+00:00',
                '2026-12-03T18:29:00.000000+00:00',
                '2026-12-03T04:30:00.000000+00:00',
                'fake', 'fake@local.test', 'user@local.test', 4, 'frozen',
                '2026-12-03T18:29:00.000000+00:00', 'day_cutoff', 'PDAY-1'
            )
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="frozen"):
        task_repo.update_status_and_feedback("t1", TaskStatus.COMPLETED, "done", fixed_clock.now_utc())

    raw = sqlite3.connect(str(db_file))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="cannot be altered"):
            raw.execute("UPDATE automation_days SET frozen_at = NULL WHERE schedule_id = 's1'")
        with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
            raw.execute("DELETE FROM automation_days WHERE schedule_id = 's1'")
    finally:
        raw.close()


def test_v2_to_v3_migration_preserves_level4_and_enforces_immutable_audit(tmp_path, fixed_clock):
    from database.migrations import _apply_v1_fresh, _migrate_v1_to_v2

    db_file = tmp_path / "v2_to_v3.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("PRAGMA foreign_keys = ON")
    now_iso = fixed_clock.now_utc().isoformat()
    _apply_v1_fresh(conn, now_iso)
    _migrate_v1_to_v2(conn, now_iso)

    # Seed a Phase 4 level-4 enrollment before upgrading to v3
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t-l4", "Legacy L4 Task", 60, "2026-12-03", "09:00:00", "pending", None, now_iso, now_iso),
    )
    sched_l4 = Schedule(
        id="sched-l4",
        schedule_date=date(2026, 12, 3),
        start_time=time(9, 0),
        end_time=time(17, 0),
        status=ScheduleStatus.CONFIRMED,
        preferred_slots=[PreferredSlot(task_id="t-l4", start_time=time(9, 0))],
        tasks=[
            ScheduledTask(
                task_id="t-l4",
                task_name="Legacy L4 Task",
                start_time=time(9, 0),
                end_time=time(10, 0),
                duration_minutes=60,
                is_preferred=True,
            )
        ],
        confirmed_at=fixed_clock.now_utc(),
    )
    conn.execute("INSERT INTO schedules VALUES (?, ?, 'draft', ?, 0)", ("sched-l4", "2026-12-03", sched_l4.model_dump_json(exclude={"legacy_unverified"}).replace('"confirmed"', '"draft"')))
    conn.execute("UPDATE schedules SET status = 'confirmed', schedule_json = ? WHERE id = 'sched-l4'", (sched_l4.model_dump_json(exclude={"legacy_unverified"}),))
    conn.execute(
        """
        INSERT INTO automation_days VALUES (
            'sched-l4', '2026-12-03', 'Asia/Kolkata', ?, '2026-12-03T18:29:00.000000+00:00',
            '2026-12-03T04:30:00.000000+00:00', 'fake', 'agent@local.test', 'user@local.test',
            4, 'active', NULL, NULL, 'PDAY-L4'
        )
        """,
        (now_iso,),
    )
    conn.commit()
    conn.close()

    assert initialize_database(db_file, clock=fixed_clock) == 4

    check = sqlite3.connect(str(db_file))
    check.execute("PRAGMA foreign_keys = ON")
    try:
        # Level-4 enrollment is preserved untouched (never silently upgraded to 5)
        lvl = check.execute(
            "SELECT feature_level FROM automation_days WHERE schedule_id = 'sched-l4'"
        ).fetchone()[0]
        assert lvl == 4

        # Insert inbound + feedback_events and verify audit rows are immutable
        check.execute(
            """
            INSERT INTO inbound_messages (
                id, mailbox_account, provider_message_id, provider_thread_id,
                schedule_id, local_date, sender_email, provider_internal_date_utc,
                discovered_at_utc, content_hash, state
            ) VALUES (
                'inb-1', 'agent@local.test', 'pm-1', 'th-1',
                'sched-l4', '2026-12-03', 'user@local.test', ?, ?, 'hash1', 'applied'
            )
            """,
            (now_iso, now_iso),
        )
        check.execute(
            """
            INSERT INTO feedback_events (
                id, inbound_id, schedule_id, task_id, local_date, outcome,
                source_internal_date_utc, source_provider_message_id,
                received_at_utc, applied_at_utc, event_disposition,
                before_status, after_status
            ) VALUES (
                'fe-1', 'inb-1', 'sched-l4', 't-l4', '2026-12-03', 'completed',
                ?, 'pm-1', ?, ?, 'applied', 'pending', 'completed'
            )
            """,
            (now_iso, now_iso, now_iso),
        )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            check.execute("UPDATE feedback_events SET outcome = 'incomplete' WHERE id = 'fe-1'")
        with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
            check.execute("DELETE FROM feedback_events WHERE id = 'fe-1'")
    finally:
        check.close()


def test_v3_to_v4_migration_preserves_l4_l5_and_enforces_report_immutability(tmp_path, fixed_clock):
    from database.migrations import _apply_v1_fresh, _migrate_v1_to_v2, _migrate_v2_to_v3

    db_file = tmp_path / "v3_to_v4.db"
    now_iso = fixed_clock.now_utc().isoformat()
    conn = sqlite3.connect(str(db_file))
    conn.execute("PRAGMA foreign_keys = ON")
    _apply_v1_fresh(conn, now_iso)
    _migrate_v1_to_v2(conn, now_iso)
    _migrate_v2_to_v3(conn, now_iso)

    v3_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "daily_reports" not in v3_tables
    assert "report_versions" not in v3_tables

    for idx, (sched_id, day_str, lvl) in enumerate((("sched-l4", "2026-12-03", 4), ("sched-l5", "2026-12-04", 5))):
        task_id = f"t-l{lvl}"
        conn.execute(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, f"Task L{lvl}", 60, day_str, "09:00:00", "pending", None, now_iso, now_iso),
        )
        sched = Schedule(
            id=sched_id,
            schedule_date=date.fromisoformat(day_str),
            start_time=time(9, 0),
            end_time=time(17, 0),
            status=ScheduleStatus.CONFIRMED,
            preferred_slots=[PreferredSlot(task_id=task_id, start_time=time(9, 0))],
            tasks=[
                ScheduledTask(
                    task_id=task_id,
                    task_name=f"Task L{lvl}",
                    start_time=time(9, 0),
                    end_time=time(10, 0),
                    duration_minutes=60,
                    is_preferred=True,
                )
            ],
            confirmed_at=fixed_clock.now_utc(),
        )
        conn.execute(
            "INSERT INTO schedules VALUES (?, ?, 'draft', ?, 0)",
            (sched_id, day_str, sched.model_dump_json(exclude={"legacy_unverified"}).replace('"confirmed"', '"draft"')),
        )
        conn.execute(
            "UPDATE schedules SET status = 'confirmed', schedule_json = ? WHERE id = ?",
            (sched.model_dump_json(exclude={"legacy_unverified"}), sched_id),
        )
        conn.execute(
            """
            INSERT INTO automation_days VALUES (
                ?, ?, 'Asia/Kolkata', ?, ?, ?, 'fake', 'agent@local.test', 'user@local.test',
                ?, 'active', NULL, NULL, ?
            )
            """,
            (sched_id, day_str, now_iso, f"{day_str}T18:29:00+00:00", f"{day_str}T04:30:00+00:00", lvl, f"PDAY-L{lvl}-{idx}"),
        )
    conn.execute(
        """
        INSERT INTO mail_outbox (
            id, message_key, schedule_id, local_date, event_id, mail_kind,
            transport_mode, sender_account, recipient_email, subject, body_text,
            rfc_message_id, correlation_marker, task_id, not_after_utc,
            created_at_utc, due_at_utc, state, attempts, updated_at_utc
        ) VALUES (
            'out-1', 'mk-1', 'sched-l5', '2026-12-04', NULL, 'REMINDER',
            'fake', 'agent@local.test', 'user@local.test', 'Sub', 'Body',
            '<mk-1@local.test>', 'PDAY-L5-1', 't-l5', NULL, ?, ?, 'sent', 1, ?
        )
        """,
        (now_iso, now_iso, now_iso),
    )
    conn.commit()
    conn.close()

    assert initialize_database(db_file, clock=fixed_clock) == 4

    check = sqlite3.connect(str(db_file))
    check.execute("PRAGMA foreign_keys = ON")
    try:
        lvl4 = check.execute("SELECT feature_level FROM automation_days WHERE schedule_id = 'sched-l4'").fetchone()[0]
        lvl5 = check.execute("SELECT feature_level FROM automation_days WHERE schedule_id = 'sched-l5'").fetchone()[0]
        assert lvl4 == 4
        assert lvl5 == 5
        row_out = check.execute("SELECT message_key, report_version FROM mail_outbox WHERE id = 'out-1'").fetchone()
        assert row_out[0] == "mk-1" and row_out[1] is None

        # Verify report immutability & finalization triggers
        check.execute(
            """
            INSERT INTO daily_reports VALUES (
                'sched-l5', '2026-12-04', 'generated', 1, '0123456789abcdef',
                '2026-12-04T18:29:00+00:00', NULL, ?, ?
            )
            """,
            (now_iso, now_iso),
        )
        check.execute(
            """
            INSERT INTO report_versions VALUES (
                'rv-1', 'sched-l5', '2026-12-04', 1, 0, 'last_task_end_ready', '0123456789abcdef',
                '{}', 'Summary text', '[]', 'deterministic', NULL, '[]', ?
            )
            """,
            (now_iso,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            check.execute("UPDATE report_versions SET narrative_summary = 'Mutated' WHERE id = 'rv-1'")
        with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
            check.execute("DELETE FROM report_versions WHERE id = 'rv-1'")
        with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
            check.execute("DELETE FROM daily_reports WHERE schedule_id = 'sched-l5'")

        check.execute(
            "UPDATE daily_reports SET state = 'finalized', finalized_at_utc = ? WHERE schedule_id = 'sched-l5'",
            (now_iso,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            check.execute("UPDATE daily_reports SET state = 'generated' WHERE schedule_id = 'sched-l5'")
        with pytest.raises(sqlite3.IntegrityError, match="finalized"):
            check.execute(
                """
                INSERT INTO report_versions VALUES (
                    'rv-2', 'sched-l5', '2026-12-04', 2, 1, 'cutoff_finalization', 'fedcba9876543210',
                    '{}', 'Summary text 2', '[]', 'deterministic', NULL, '[]', ?
                )
                """,
                (now_iso,),
            )
    finally:
        check.close()
