"""Tests for structured session working memory, batch commits, and day rollover."""

from __future__ import annotations

from datetime import timedelta, time

from services.planning_session import PlanningSession


def test_pending_merge_ambiguity_batch_commit_and_no_readd(app_services, fixed_clock):
    session = PlanningSession(
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
    )

    # Turn 1: DSA complete, meditation/jobs/class incomplete, class has 2pm preference
    r1 = session.apply_action(action="upsert_pending", name="DSA", duration_minutes=120)
    r2 = session.apply_action(action="upsert_pending", name="Meditation")
    r3 = session.apply_action(action="upsert_pending", name="Jobs")
    r4 = session.apply_action(
        action="upsert_pending", name="Class", preferred_time_expr="2pm"
    )
    assert r1["data"]["pending_item"]["ready"] is True
    assert r2["data"]["pending_item"]["missing_fields"] == ["duration_minutes"]
    assert r3["data"]["pending_item"]["missing_fields"] == ["duration_minutes"]
    assert r4["data"]["pending_item"]["preferred_start_time"] == "14:00"
    assert r4["data"]["pending_item"]["missing_fields"] == ["duration_minutes"]

    # Ambiguous bare hour and vague night expression flagged
    r_vague = session.apply_action(
        action="upsert_pending", name="German", preferred_time_expr="at night"
    )
    assert r_vague["data"]["pending_item"]["preference_ambiguous"] is True

    # Follow-up fills missing durations for meditation/jobs/class while preserving DSA 120 & Class 14:00
    session.apply_action(action="upsert_pending", name="Meditation", duration_minutes=30)
    session.apply_action(action="upsert_pending", name="Jobs", duration_minutes=45)
    session.apply_action(action="upsert_pending", name="Class", duration_minutes=180)

    commit_res = session.apply_action(action="commit_ready", operation_id="batch-1")
    assert commit_res["success"] is True
    assert commit_res["data"]["committed_count"] == 4
    assert len(commit_res["data"]["remaining_incomplete"]) == 1  # German still pending

    saved = app_services.task_service.get_tasks()
    assert len(saved) == 4
    class_task = app_services.task_service.resolve_task("Class")
    assert class_task.duration_minutes == 180
    assert class_task.preferred_start_time == time(14, 0)

    # Resolving German and committing again must NOT re-add the earlier 4 tasks
    session.apply_action(
        action="upsert_pending",
        name="German",
        duration_minutes=60,
        preferred_time_expr="21:00",
    )
    commit2 = session.apply_action(action="commit_ready", operation_id="batch-2")
    assert commit2["data"]["committed_count"] == 1
    assert len(app_services.task_service.get_tasks()) == 5


def test_cancel_pending_and_day_rollover_preserves_durable_db(app_services, fixed_clock):
    session = PlanningSession(
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
    )
    app_services.task_service.add_task("Persisted", 60)
    session.apply_action(action="upsert_pending", name="Temp Task")
    session.apply_action(action="set_window", window_start="09:00", window_end="18:00")
    cancel_res = session.apply_action(action="cancel_pending", name="Temp Task")
    assert cancel_res["success"] is True
    assert session.state.uncommitted_items() == []

    # Rollover clears transient pending/window context in memory, not DB tasks
    session.apply_action(action="upsert_pending", name="Tomorrow Forgotten")
    fixed_clock.advance_to(fixed_clock.now_local() + timedelta(days=1))
    assert session.check_day_rollover() is True
    assert session.state.uncommitted_items() == []
    assert session.state.window_start is None
    assert len(app_services.task_repository.get_by_date(fixed_clock.today() - timedelta(days=1))) == 1
