"""Pure SchedulingEngine tests including greedy counterexample and bounded search."""

from __future__ import annotations

from datetime import date, time

import pytest

from core.errors import (
    AllocationLimitError,
    InsufficientTimeError,
    NoContiguousSlotError,
    OutOfWindowError,
    SchedulingConflictError,
)
from models.schedule import PreferredSlot, ScheduleRequest
from models.task import Task
from services.scheduling_engine import SchedulingEngine


def _make_task(name: str, minutes: int, pref: time | None = None) -> Task:
    return Task(
        name=name,
        duration_minutes=minutes,
        task_date=date(2026, 12, 3),
        preferred_start_time=pref,
    )


def test_preferred_first_and_adjacent_intervals():
    engine = SchedulingEngine()
    t_class = _make_task("Class", 180, time(15, 0))
    t_gym = _make_task("Gym", 60, time(18, 0))
    t_dsa = _make_task("DSA", 120)

    req = ScheduleRequest(
        start_time=time(9, 0),
        end_time=time(22, 0),
        preferred_slots=[
            PreferredSlot(task_id=t_class.id, start_time=time(15, 0)),
            PreferredSlot(task_id=t_gym.id, start_time=time(18, 0)),
        ],
    )
    scheduled = engine.allocate([t_dsa, t_class, t_gym], req)
    assert len(scheduled) == 3
    assert [s.task_name for s in scheduled] == ["DSA", "Class", "Gym"]
    assert scheduled[1].end_time == scheduled[2].start_time == time(18, 0)


def test_overlap_identifies_both_tasks_and_overlap_minutes():
    engine = SchedulingEngine()
    t_class = _make_task("Class", 180)
    t_gym = _make_task("Gym", 60)

    req = ScheduleRequest(
        start_time=time(9, 0),
        end_time=time(22, 0),
        preferred_slots=[
            PreferredSlot(task_id=t_class.id, start_time=time(15, 0)),
            PreferredSlot(task_id=t_gym.id, start_time=time(17, 0)),
        ],
    )
    with pytest.raises(SchedulingConflictError) as exc:
        engine.allocate([t_class, t_gym], req)
    assert "Class" in exc.value.message
    assert "Gym" in exc.value.message
    assert "60" in exc.value.message


def test_out_of_window_and_insufficient_time():
    engine = SchedulingEngine()
    t1 = _make_task("Late task", 120)
    with pytest.raises(OutOfWindowError):
        engine.allocate(
            [t1],
            ScheduleRequest(
                start_time=time(9, 0),
                end_time=time(18, 0),
                preferred_slots=[PreferredSlot(task_id=t1.id, start_time=time(17, 0))],
            ),
        )

    t2 = _make_task("Too long", 600)
    with pytest.raises(InsufficientTimeError):
        engine.allocate(
            [t2],
            ScheduleRequest(start_time=time(9, 0), end_time=time(17, 0)),
        )


def test_greedy_first_fit_counterexample_solved_by_bounded_search():
    """Gaps of 4h (09:00-13:00) and 3h (14:00-17:00) separated by 1h fixed task (13:00-14:00).
    Flexible tasks: 2h, 2h, 3h. Naive first-fit puts 2h+2h in 4h gap and fails on 3h? No:
    Order [2h, 3h, 2h] or [2h, 2h] vs [3h, 2h, 2h]:
    With order [2h, 3h, 2h] -> first-fit puts 2h in 4h (leaves 2h), 3h in 3h (leaves 0h), 2h in 2h (succeeds).
    With order [2h, 1h, 1h, 3h] -> first-fit puts 2h+1h+1h into 4h gap (leaves 0h), then 3h? That fits in 3h.
    True counterexample: flexible tasks [2h, 2h, 3h] in gaps 4h & 3h? Wait: 2h+2h=4h, 3h=3h fits!
    Wait: what fails naive first-fit on gaps 4h & 3h with durations 3h, 2h, 2h?
    If tasks are [1h, 2h, 2h, 2h]? No: tasks [2h, 2h, 3h] if 2h+2h fills 4h, 3h fills 3h!
    Aha: tasks [1h, 3h, 3h] in gaps 4h & 3h -> first-fit puts 1h in 4h (rem 3h), 3h in 3h (rem 0h), 3h in 3h!
    True first-fit failure on gaps 4h and 3h:
    Flexible tasks [1h, 1h, 2h, 3h]? Wait: 1h+1h+2h=4h, 3h=3h.
    If order is [1h, 2h, 1h, 3h] in gaps 4h & 3h:
    first-fit puts 1h in 4h (rem 3h), 2h in 4h (rem 1h), 1h in 4h (rem 0h), 3h in 3h (ok).
    What about tasks [2h, 1h, 3h]? Wait: gaps 4h (09-13) and 3h (14-17), tasks:
    120m (2h), 180m (3h)? Total 5h.
    How about tasks [120, 90, 90, 120] in gaps [240, 180]:
    Wait: 120+90=210 (rem 30), 90 in 180 (rem 90), 120 fails! Whereas (120+120=240, 90+90=180) succeeds!
    Let's test [120, 90, 90, 120] in 4h (240m) and 3h (180m) separated by 1h fixed separator!
    """
    engine = SchedulingEngine()
    sep = _make_task("Separator", 60)
    f1 = _make_task("Flex A", 120)
    f2 = _make_task("Flex B", 90)
    f3 = _make_task("Flex C", 90)
    f4 = _make_task("Flex D", 120)

    req = ScheduleRequest(
        start_time=time(9, 0),
        end_time=time(17, 0),
        preferred_slots=[PreferredSlot(task_id=sep.id, start_time=time(13, 0))],
    )
    # Naive first-fit puts Flex A (120) + Flex B (90) in [9:00-13:00] leaving 30m,
    # puts Flex C (90) in [14:00-17:00] leaving 90m, and fails on Flex D (120)!
    assert engine._first_fit_assign([f1, f2, f3, f4], [(780, 840)], 540, 1020) is None

    scheduled = engine.allocate([sep, f1, f2, f3, f4], req)
    assert len(scheduled) == 5
    assert {s.task_id for s in scheduled} == {sep.id, f1.id, f2.id, f3.id, f4.id}


def test_fragmented_infeasible_vs_allocation_limit_reached():
    # Two gaps of 90m each (total 180m), task needs 120m -> NO_CONTIGUOUS_SLOT
    engine = SchedulingEngine()
    sep = _make_task("Mid", 60)
    big = _make_task("Big", 120)
    req = ScheduleRequest(
        start_time=time(9, 0),
        end_time=time(13, 0),
        preferred_slots=[PreferredSlot(task_id=sep.id, start_time=time(10, 30))],
    )
    with pytest.raises(NoContiguousSlotError):
        engine.allocate([sep, big], req)

    # Tiny state budget triggers ALLOCATION_LIMIT_REACHED instead of claiming impossible
    tight_engine = SchedulingEngine(max_search_states=1)
    sep2 = _make_task("Sep", 60)
    f1 = _make_task("F1", 120)
    f2 = _make_task("F2", 90)
    f3 = _make_task("F3", 90)
    f4 = _make_task("F4", 120)
    req2 = ScheduleRequest(
        start_time=time(9, 0),
        end_time=time(17, 0),
        preferred_slots=[PreferredSlot(task_id=sep2.id, start_time=time(13, 0))],
    )
    with pytest.raises(AllocationLimitError):
        tight_engine.allocate([sep2, f1, f2, f3, f4], req2)
