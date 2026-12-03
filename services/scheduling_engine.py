
from datetime import time

from models.task import Task
from models.schedule import (
    ScheduleRequest,
    ScheduledTask
)


class SchedulingEngine:

    @staticmethod
    def to_minutes(value: time) -> int:
        return value.hour * 60 + value.minute


    @staticmethod
    def to_time(minutes: int) -> time:

        hours, remaining_minutes = divmod(
            minutes, 60
        )

        return time(
            hour=hours,
            minute=remaining_minutes
        )


    @staticmethod
    def overlaps(
        start_a: int,
        end_a: int,
        start_b: int,
        end_b: int
    ) -> bool:

        return start_a < end_b and start_b < end_a


    def find_available_slot(
        self,
        occupied: list[tuple[int, int]],
        window_start: int,
        window_end: int,
        duration: int
    ) -> int | None:

        cursor = window_start

        for start, end in sorted(occupied):

            if cursor + duration <= start:
                return cursor

            cursor = max(cursor, end)

        if cursor + duration <= window_end:
            return cursor

        return None


    def allocate(
        self,
        tasks: list[Task],
        request: ScheduleRequest
    ) -> list[ScheduledTask]:

        if not tasks:
            raise ValueError(
                "No tasks available for scheduling."
            )

        window_start = self.to_minutes(
            request.start_time
        )

        window_end = self.to_minutes(
            request.end_time
        )

        available_minutes = window_end - window_start

        required_minutes = sum(
            task.duration_minutes
            for task in tasks
        )

        if required_minutes > available_minutes:
            raise ValueError(
                f"Tasks require {required_minutes} minutes, "
                f"but only {available_minutes} are available."
            )

        task_map = {
            task.id: task for task in tasks
        }

        occupied = []
        scheduled = []
        allocated_ids = set()

        # STEP 1: Allocate preferred tasks first

        for preference in request.preferred_slots:

            task = task_map.get(preference.task_id)

            if task is None:
                raise ValueError(
                    "Preferred task was not found."
                )

            start = self.to_minutes(
                preference.start_time
            )

            end = start + task.duration_minutes

            if start < window_start or end > window_end:
                raise ValueError(
                    f"{task.name} is outside the available "
                    "time window."
                )

            for occupied_start, occupied_end in occupied:

                if self.overlaps(
                    start,
                    end,
                    occupied_start,
                    occupied_end
                ):
                    raise ValueError(
                        f"Preferred slot for {task.name} "
                        "overlaps another task."
                    )

            scheduled.append(
                ScheduledTask(
                    task_id=task.id,
                    task_name=task.name,
                    start_time=self.to_time(start),
                    end_time=self.to_time(end),
                    duration_minutes=task.duration_minutes,
                    is_preferred=True
                )
            )

            occupied.append((start, end))
            allocated_ids.add(task.id)

        # STEP 2: Allocate remaining flexible tasks

        for task in tasks:

            if task.id in allocated_ids:
                continue

            start = self.find_available_slot(
                occupied=occupied,
                window_start=window_start,
                window_end=window_end,
                duration=task.duration_minutes
            )

            if start is None:
                raise ValueError(
                    f"No continuous time slot is available "
                    f"for {task.name}. Try changing preferred "
                    "slots or the available time window."
                )

            end = start + task.duration_minutes

            scheduled.append(
                ScheduledTask(
                    task_id=task.id,
                    task_name=task.name,
                    start_time=self.to_time(start),
                    end_time=self.to_time(end),
                    duration_minutes=task.duration_minutes,
                    is_preferred=False
                )
            )

            occupied.append((start, end))

        # STEP 3: Return tasks in chronological order

        return sorted(
            scheduled,
            key=lambda task: task.start_time
        )
