"""Domain model validation tests (Task, Schedule, PlanningDay)."""

from datetime import date, time

import pytest
from pydantic import ValidationError as PydanticValidationError

from models.schedule import PlanningDay, PreferredSlot, Schedule, ScheduleRequest, ScheduledTask
from models.task import Task, TaskCreate, TaskStatus


def test_task_model_bounds_and_preferred_time():
    task = Task(
        name="  Learn LangChain  ",
        duration_minutes=120,
        task_date=date(2026, 12, 3),
        preferred_start_time="14:00:00",
    )
    assert task.name == "Learn LangChain"
    assert task.preferred_start_time == time(14, 0)
    assert task.status == TaskStatus.PENDING

    with pytest.raises(PydanticValidationError):
        TaskCreate(name="x" * 201, duration_minutes=30, task_date=date(2026, 12, 3))

    with pytest.raises(PydanticValidationError):
        TaskCreate(name="   ", duration_minutes=30, task_date=date(2026, 12, 3))

    with pytest.raises(PydanticValidationError):
        TaskCreate(name="Valid", duration_minutes=0, task_date=date(2026, 12, 3))

    with pytest.raises(PydanticValidationError):
        TaskCreate(name="Valid", duration_minutes=True, task_date=date(2026, 12, 3))  # type: ignore[arg-type]


def test_schedule_model_enforces_invariants():
    req = ScheduleRequest(
        start_time=time(9, 0),
        end_time=time(18, 0),
        preferred_slots=[PreferredSlot(task_id="t1", start_time=time(14, 0))],
    )
    assert req.start_time == time(9, 0)

    with pytest.raises(PydanticValidationError):
        ScheduleRequest(start_time=time(18, 0), end_time=time(9, 0))

    with pytest.raises(PydanticValidationError):
        ScheduleRequest(
            start_time=time(9, 0),
            end_time=time(18, 0),
            preferred_slots=[
                PreferredSlot(task_id="t1", start_time=time(10, 0)),
                PreferredSlot(task_id="t1", start_time=time(12, 0)),
            ],
        )

    # Overlapping scheduled tasks rejected
    with pytest.raises(PydanticValidationError):
        Schedule(
            schedule_date=date(2026, 12, 3),
            start_time=time(9, 0),
            end_time=time(18, 0),
            tasks=[
                ScheduledTask(
                    task_id="t1",
                    task_name="A",
                    start_time=time(9, 0),
                    end_time=time(11, 0),
                    duration_minutes=120,
                ),
                ScheduledTask(
                    task_id="t2",
                    task_name="B",
                    start_time=time(10, 30),
                    end_time=time(11, 30),
                    duration_minutes=60,
                ),
            ],
        )

    # PlanningDay requires paired endpoints or both None
    with pytest.raises(PydanticValidationError):
        PlanningDay(schedule_date=date(2026, 12, 3), start_time=time(9, 0), end_time=None)
