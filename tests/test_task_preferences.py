"""Tests for task preferences, unique matching, no-op edits, and atomic draft regeneration."""

from __future__ import annotations

from datetime import timedelta, time

import pytest

from core.errors import (
    AmbiguousEntityError,
    NotFoundError,
    ScheduleLockedError,
    SchedulingConflictError,
    ValidationError,
)
from models.task import DraftImpact


def test_task_preference_add_update_noop_and_clear(app_services):
    ts = app_services.task_service
    ss = app_services.schedule_service

    r_dsa = ts.add_task("DSA", 120)
    r_class = ts.add_task("Class", 180, preferred_start_time="2:00 PM")
    assert r_class.task is not None
    assert r_class.task.preferred_start_time == time(14, 0)

    draft, changed = ss.create_schedule("09:00", "22:00")
    assert changed is True

    # No-op duration/name update must NOT invalidate draft
    noop_upd = ts.update_task(r_dsa.task.id, name="DSA", duration_minutes=120)
    assert noop_upd.changed is False
    assert noop_upd.draft_impact == DraftImpact.UNCHANGED
    assert ss.get_schedule().id == draft.id

    # No-op preference set must NOT regenerate/change draft
    noop_pref = ts.set_preferred_slot(r_class.task.id, "14:00")
    assert noop_pref.changed is False
    assert noop_pref.draft_impact == DraftImpact.UNCHANGED
    assert ss.get_schedule().id == draft.id

    # Update Class preference to 3pm -> atomically regenerates draft with new ID, keeping duration 180
    regen = ts.set_preferred_slot(r_class.task.id, "3:00 PM")
    assert regen.changed is True
    assert regen.draft_impact == DraftImpact.REGENERATED
    assert regen.new_schedule_id != draft.id
    assert regen.task.duration_minutes == 180
    assert regen.task.preferred_start_time == time(15, 0)

    new_sched = ss.get_schedule()
    assert new_sched is not None
    class_slot = next(t for t in new_sched.tasks if t.task_id == r_class.task.id)
    assert class_slot.start_time == time(15, 0)
    assert class_slot.end_time == time(18, 0)

    # Clear preference -> flexible, draft regenerated
    cleared = ts.remove_preferred_slot(r_class.task.id)
    assert cleared.changed is True
    assert cleared.draft_impact == DraftImpact.REGENERATED
    assert cleared.task.preferred_start_time is None

    # Repeat clear -> no-op
    cleared_again = ts.remove_preferred_slot(r_class.task.id)
    assert cleared_again.changed is False
    assert cleared_again.draft_impact == DraftImpact.UNCHANGED


def test_failed_preference_edit_rolls_back_and_preserves_old_draft(app_services):
    ts = app_services.task_service
    ss = app_services.schedule_service

    t_class = ts.add_task("Class", 180, preferred_start_time="15:00").task
    t_gym = ts.add_task("Gym", 60, preferred_start_time="18:00").task
    draft, _ = ss.create_schedule("09:00", "22:00")

    # Moving Gym to 17:00 overlaps Class (15:00-18:00) -> must roll back BOTH Gym pref and old draft!
    with pytest.raises(SchedulingConflictError) as exc_info:
        ts.set_preferred_slot(t_gym.id, "17:00")
    assert "Class" in exc_info.value.message
    assert "Gym" in exc_info.value.message
    assert "60" in exc_info.value.message

    gym_after = app_services.task_repository.get_by_id(t_gym.id)
    assert gym_after is not None
    assert gym_after.preferred_start_time == time(18, 0)
    sched_after = ss.get_schedule()
    assert sched_after is not None
    assert sched_after.id == draft.id


def test_structural_edit_invalidates_draft_but_preserves_window(app_services):
    ts = app_services.task_service
    ss = app_services.schedule_service

    t1 = ts.add_task("Meditation", 30).task
    ss.create_schedule("09:00", "22:00")

    upd = ts.update_task(t1.id, duration_minutes=15)
    assert upd.draft_impact == DraftImpact.INVALIDATED
    assert ss.get_schedule() is None

    window = ss.get_planning_window()
    assert window is not None
    assert window.start_time == time(9, 0)
    assert window.end_time == time(22, 0)


def test_resolve_task_unique_ambiguous_missing_and_foreign_date(app_services, fixed_clock):
    ts = app_services.task_service
    ts.add_task("Study Python", 60)
    ts.add_task("Study SQL", 45)

    with pytest.raises(AmbiguousEntityError):
        ts.resolve_task("Study")

    with pytest.raises(NotFoundError):
        ts.resolve_task("Nonexistent")

    # Task from yesterday cannot be edited today
    yesterday_task = ts.add_task("Old task", 30).task
    fixed_clock.advance_to(fixed_clock.now_local() + timedelta(days=1))
    with pytest.raises(ValidationError, match="today"):
        ts.update_task(yesterday_task.id, duration_minutes=45)


def test_locked_schedule_blocks_task_mutations(app_services):
    ts = app_services.task_service
    ss = app_services.schedule_service

    t1 = ts.add_task("DSA", 60).task
    draft, _ = ss.create_schedule("09:00", "12:00")
    ss.confirm_schedule(draft.id)

    with pytest.raises(ScheduleLockedError):
        ts.add_task("Gym", 60)
    with pytest.raises(ScheduleLockedError):
        ts.update_task(t1.id, duration_minutes=30)
    with pytest.raises(ScheduleLockedError):
        ts.set_preferred_slot(t1.id, "10:00")
    with pytest.raises(ScheduleLockedError):
        ts.delete_task(t1.id)
