
from datetime import date, time

from models.task import Task
from models.schedule import (
    ScheduleRequest,
    PreferredSlot
)

from services.scheduling_engine import SchedulingEngine


tasks = [
    Task(
        name="Learn LangChain",
        duration_minutes=120,
        task_date=date.today()
    ),
    Task(
        name="Read book",
        duration_minutes=30,
        task_date=date.today()
    ),
    Task(
        name="Study Python",
        duration_minutes=90,
        task_date=date.today()
    ),
    Task(
        name="Gym",
        duration_minutes=60,
        task_date=date.today()
    )
]

request = ScheduleRequest(
    start_time=time(9, 0),
    end_time=time(19, 0),
    preferred_slots=[
        PreferredSlot(
            task_id=tasks[3].id,
            start_time=time(17, 0)
        )
    ]
)

engine = SchedulingEngine()

schedule = engine.allocate(tasks, request)

for task in schedule:

    print(
        task.task_name,
        task.start_time,
        task.end_time
    )
