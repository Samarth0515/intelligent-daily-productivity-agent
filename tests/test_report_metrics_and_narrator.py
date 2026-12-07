"""Tests for Phase 6 deterministic report metrics, digest stability, and grounded narrator."""

from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from models.automation import AutomationDay, AutomationTaskSnapshot, TransportMode
from models.schedule import Schedule, ScheduleStatus, ScheduledTask
from models.task import Task, TaskStatus
from services.report_metrics import compute_daily_metrics, compute_meaningful_digest
from services.report_narrator import ReportNarrator, verify_narrative_grounding

TZ = ZoneInfo("Asia/Kolkata")


class _ScriptedNarrativeModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def invoke(self, _messages):
        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return type("Resp", (), {"content": item})()


def _sample_day_and_tasks():
    day = AutomationDay(
        schedule_id="sched-1",
        local_date=date(2026, 12, 3),
        timezone="Asia/Kolkata",
        activated_at=datetime(2026, 12, 3, 8, 30, tzinfo=TZ).astimezone(ZoneInfo("UTC")),
        cutoff_utc=datetime(2026, 12, 3, 23, 59, tzinfo=TZ).astimezone(ZoneInfo("UTC")),
        last_task_end_utc=datetime(2026, 12, 3, 19, 0, tzinfo=TZ).astimezone(ZoneInfo("UTC")),
        transport_mode=TransportMode.FAKE,
        sender_account="agent@local.test",
        recipient_email="user@local.test",
        feature_level=6,
        correlation_marker="PDAY-20261203-sched-1",
    )
    schedule = Schedule(
        id="sched-1",
        schedule_date=date(2026, 12, 3),
        start_time=time(9, 0),
        end_time=time(21, 0),
        status=ScheduleStatus.CONFIRMED,
        tasks=[
            ScheduledTask(task_id="t1", task_name="DSA", start_time=time(9, 0), end_time=time(10, 0), duration_minutes=60),
            ScheduledTask(task_id="t2", task_name="ML", start_time=time(10, 0), end_time=time(12, 0), duration_minutes=120),
            ScheduledTask(task_id="t3", task_name="Gym", start_time=time(18, 0), end_time=time(19, 0), duration_minutes=60),
        ],
    )
    snaps = [
        AutomationTaskSnapshot(
            id=f"s{i}",
            schedule_id="sched-1",
            task_id=item.task_id,
            task_order=i,
            task_name=item.task_name,
            duration_minutes=item.duration_minutes,
            start_time_local=item.start_time,
            end_time_local=item.end_time,
            start_time_utc=datetime.combine(date(2026, 12, 3), item.start_time, tzinfo=TZ).astimezone(ZoneInfo("UTC")),
            end_time_utc=datetime.combine(date(2026, 12, 3), item.end_time, tzinfo=TZ).astimezone(ZoneInfo("UTC")),
        )
        for i, item in enumerate(schedule.tasks)
    ]
    tasks = {
        "t1": Task(id="t1", name="DSA", duration_minutes=60, task_date=date(2026, 12, 3), status=TaskStatus.COMPLETED, feedback="Done 2 trees"),
        "t2": Task(id="t2", name="ML", duration_minutes=120, task_date=date(2026, 12, 3), status=TaskStatus.PARTIALLY_COMPLETED, feedback="Half done"),
        "t3": Task(id="t3", name="Gym", duration_minutes=60, task_date=date(2026, 12, 3), status=TaskStatus.AWAITING_FEEDBACK),
    }
    return day, schedule, snaps, tasks


def test_metrics_zero_divide_and_distinctions():
    day, schedule, snaps, tasks = _sample_day_and_tasks()

    # Zero-task safety
    zero_m = compute_daily_metrics(day=day, schedule=None, task_snapshots=[], tasks_by_id={})
    assert zero_m.planned_count == 0
    assert zero_m.completion_rate_pct == "0.0%"
    assert zero_m.confirmed_feedback_coverage_pct == "0.0%"
    assert zero_m.completed_planned_minutes == 0

    # Mixed outcomes: partial != completed, awaiting_feedback != incomplete
    m = compute_daily_metrics(day=day, schedule=schedule, task_snapshots=snaps, tasks_by_id=tasks)
    assert m.planned_count == 3
    assert m.planned_minutes == 240
    assert m.window_minutes == 720
    assert m.free_minutes == 480
    assert m.completed_count == 1
    assert m.partially_completed_count == 1
    assert m.incomplete_count == 0
    assert m.awaiting_feedback_count == 1
    assert m.unconfirmed_count == 1
    assert m.confirmed_feedback_count == 2
    assert m.remaining_not_fully_completed_count == 2
    assert m.completed_planned_minutes == 60
    assert m.partially_completed_planned_minutes == 120
    assert m.unconfirmed_planned_minutes == 60
    assert m.completion_rate_pct == "33.3%"
    assert m.confirmed_feedback_coverage_pct == "66.7%"


def test_meaningful_digest_stability_across_non_feedback_transitions_and_whitespace():
    day, schedule, snaps, tasks = _sample_day_and_tasks()
    m1 = compute_daily_metrics(day=day, schedule=schedule, task_snapshots=snaps, tasks_by_id=tasks)
    d1 = compute_meaningful_digest(m1)

    # Non-feedback lifecycle changes on unconfirmed task + whitespace in feedback must NOT alter digest
    tasks["t3"] = tasks["t3"].model_copy(update={"status": TaskStatus.PENDING})
    tasks["t1"] = tasks["t1"].model_copy(update={"feedback": "  Done   2   trees  "})
    m2 = compute_daily_metrics(day=day, schedule=schedule, task_snapshots=snaps, tasks_by_id=tasks)
    d2 = compute_meaningful_digest(m2)
    assert d1 == d2

    # Substantive status update changes digest
    tasks["t3"] = tasks["t3"].model_copy(update={"status": TaskStatus.COMPLETED, "feedback": "Leg day done"})
    m3 = compute_daily_metrics(day=day, schedule=schedule, task_snapshots=snaps, tasks_by_id=tasks)
    assert compute_meaningful_digest(m3) != d1


def test_narrator_grounding_verification_and_deterministic_fallbacks():
    day, schedule, snaps, tasks = _sample_day_and_tasks()
    m = compute_daily_metrics(day=day, schedule=schedule, task_snapshots=snaps, tasks_by_id=tasks)

    # 1. Disabled -> deterministic
    det = ReportNarrator(model=None, enabled=False).generate(m)
    assert det.narrative_source == "deterministic"
    assert verify_narrative_grounding(det.output, m) == []

    # 2. Grounded scripted LLM -> llm_verified
    valid_json = (
        '{"summary": "Completed 1 of 3 planned tasks (33.3% completion rate, 60 planned minutes completed). '
        '1 task is partially completed and 1 task is unconfirmed.", '
        '"next_day_suggestions": ["Follow up on the 1 unconfirmed task before cutoff."]}'
    )
    ok_res = ReportNarrator(
        model=_ScriptedNarrativeModel([valid_json]), enabled=True
    ).generate(m)
    assert ok_res.narrative_source == "llm_verified"

    # 3. Hallucinated score / number -> rejected and falls back cleanly
    bad_json = (
        '{"summary": "Great productivity score of 92 with 150 actual minutes focused!", '
        '"next_day_suggestions": []}'
    )
    bad_res = ReportNarrator(
        model=_ScriptedNarrativeModel([bad_json]), enabled=True
    ).generate(m)
    assert bad_res.narrative_source == "llm_fallback_deterministic"
    assert "92" not in bad_res.output.summary

    # 4. Timeout / runtime exception -> deterministic fallback without throwing
    err_res = ReportNarrator(
        model=_ScriptedNarrativeModel([TimeoutError("Groq timeout")]), enabled=True
    ).generate(m)
    assert err_res.narrative_source == "llm_fallback_deterministic"
    assert "33.3%" in err_res.output.summary
