"""Tests for ScheduleService persistence, stale approval, locking, and Phase 4 read API."""

from __future__ import annotations

import sqlite3
from datetime import time

import pytest

from core.errors import (
    MissingInformationError,
    ScheduleLockedError,
    SchedulingConflictError,
    StaleDraftError,
)
from models.schedule import ScheduleStatus
from models.task import TaskStatus


def test_partial_window_reuse_and_saving_valid_window_on_conflict(app_services):
    ts = app_services.task_service
    ss = app_services.schedule_service

    ts.add_task("Class", 180, preferred_start_time="15:00")
    ts.add_task("Gym", 60, preferred_start_time="17:00")

    # Missing window raises MissingInformationError
    with pytest.raises(MissingInformationError):
        ss.create_schedule()

    # First allocation fails on conflict, yet valid window IS saved in planning_days
    with pytest.raises(SchedulingConflictError):
        ss.create_schedule("09:00", "22:00")

    window = ss.get_planning_window()
    assert window is not None
    assert window.start_time == time(9, 0)
    assert window.end_time == time(22, 0)

    # Fix Gym preference to 18:00, then create_schedule with omitted endpoints reuses 09:00-22:00!
    gym = ts.resolve_task("Gym")
    ts.set_preferred_slot(gym.id, "18:00")
    draft, changed = ss.create_schedule()
    assert changed is True
    assert draft.start_time == time(9, 0)
    assert draft.end_time == time(22, 0)

    # Change ONLY end_time -> preserves persisted start_time 09:00 and preferences
    draft2, changed2 = ss.create_schedule(end_time="21:00")
    assert changed2 is True
    assert draft2.id != draft.id
    assert draft2.start_time == time(9, 0)
    assert draft2.end_time == time(21, 0)
    assert len(draft2.preferred_slots) == 2

    # Identical create_schedule reuses draft2 ID (no-op)
    draft_same, changed_same = ss.create_schedule("09:00", "21:00")
    assert changed_same is False
    assert draft_same.id == draft2.id


def test_failed_replacement_preserves_old_draft_and_window(app_services):
    ts = app_services.task_service
    ss = app_services.schedule_service

    ts.add_task("Class", 180, preferred_start_time="15:00")
    draft, _ = ss.create_schedule("09:00", "22:00")

    # Shrinking window to 17:00 fails -> old draft and 09:00-22:00 window preserved!
    with pytest.raises(Exception):
        ss.create_schedule(end_time="17:00")

    after = ss.get_schedule()
    assert after is not None
    assert after.id == draft.id
    assert after.end_time == time(22, 0)


def test_confirm_stale_idempotent_db_locks_and_phase4_api(app_services, fixed_clock):
    ts = app_services.task_service
    ss = app_services.schedule_service

    t1 = ts.add_task("DSA", 120).task
    draft1, _ = ss.create_schedule("09:00", "18:00")
    draft2, _ = ss.create_schedule("09:00", "19:00")

    # Stale ID rejected
    with pytest.raises(StaleDraftError):
        ss.confirm_schedule(draft1.id)

    # Phase 4 read API returns None for draft
    assert ss.get_confirmed_schedule_for_phase4() is None

    # Confirm reviewed draft2
    confirmed, already = ss.confirm_schedule(draft2.id)
    assert already is False
    assert confirmed.status == ScheduleStatus.CONFIRMED

    # Repeated same-ID confirmation is safe & idempotent
    confirmed_again, already_again = ss.confirm_schedule(draft2.id)
    assert already_again is True
    assert confirmed_again.id == draft2.id

    # Direct DB-level structural lock blocks raw SQL tampering
    db_path = app_services.schedule_repository.db_path
    conn = sqlite3.connect(str(db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="locked"):
            conn.execute(
                "UPDATE tasks SET duration_minutes = 30 WHERE id = ?",
                (t1.id,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="Locked"):
            conn.execute(
                "DELETE FROM schedules WHERE id = ?",
                (draft2.id,),
            )
    finally:
        conn.close()

    # Dedicated future Phase 5 status-only path succeeds WITHOUT modifying confirmed schedule
    app_services.task_repository.update_status_and_feedback(
        t1.id, TaskStatus.COMPLETED, "Done", fixed_clock.now_utc()
    )
    sched_after = ss.get_schedule()
    assert sched_after is not None
    assert sched_after.status == ScheduleStatus.CONFIRMED
    assert sched_after.tasks[0].duration_minutes == 120

    # Phase 4 read API exposes confirmed tasks with UTC conversions
    p4 = ss.get_confirmed_schedule_for_phase4()
    assert p4 is not None
    assert p4["schedule_id"] == draft2.id
    assert p4["timezone"] == "Asia/Kolkata"
    assert p4["tasks"][0]["start_time_local"] == "09:00"
    assert p4["tasks"][0]["start_time_utc"].endswith("+00:00")
