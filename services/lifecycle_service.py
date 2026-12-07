"""Trusted task & schedule lifecycle transitions with cutoff and freeze guards (Phase 4)."""

from __future__ import annotations

from datetime import datetime
from sqlite3 import Connection

from core.errors import CutoffExceededError, DayFrozenError
from models.automation import AutomationDay, AutomationEvent, AutomationTaskSnapshot
from models.schedule import ScheduleStatus
from models.task import Task, TaskStatus
from repositories.automation_repository import AutomationRepository
from repositories.feedback_repository import FeedbackRepository
from repositories.schedule_repository import ScheduleRepository
from repositories.task_repository import TaskRepository

TERMINAL_FEEDBACK_STATUSES = frozenset(
    {
        TaskStatus.COMPLETED,
        TaskStatus.PARTIALLY_COMPLETED,
        TaskStatus.INCOMPLETE,
    }
)


class LifecycleService:
    def __init__(
        self,
        *,
        task_repository: TaskRepository,
        schedule_repository: ScheduleRepository,
        automation_repository: AutomationRepository,
        feedback_repository: FeedbackRepository | None = None,
    ):
        self.task_repository = task_repository
        self.schedule_repository = schedule_repository
        self.automation_repository = automation_repository
        self.feedback_repository = feedback_repository

    def apply_guarded_status(
        self,
        day: AutomationDay,
        task: Task,
        new_status: TaskStatus,
        *,
        now_utc: datetime,
        connection: Connection,
        allow_during_freeze_recovery: bool = False,
    ) -> Task:
        """Apply a lifecycle status change while preserving terminal feedback and freeze locks."""
        if day.frozen_at is not None:
            raise DayFrozenError()
        if not allow_during_freeze_recovery and now_utc >= day.cutoff_utc:
            raise CutoffExceededError()
        if task.status in TERMINAL_FEEDBACK_STATUSES:
            return task
        if task.status == new_status:
            return task
        return self.task_repository.update_status_and_feedback(
            task.id,
            new_status,
            task.feedback,
            now_utc,
            connection=connection,
        )

    def handle_task_start(
        self,
        day: AutomationDay,
        snapshot: AutomationTaskSnapshot,
        *,
        now_utc: datetime,
        connection: Connection,
    ) -> bool:
        """Transition PENDING -> IN_PROGRESS at start (or AWAITING_FEEDBACK if already past end)."""
        if day.frozen_at is not None or now_utc >= day.cutoff_utc:
            return False
        task = self.task_repository.get_by_id(snapshot.task_id, connection)
        if task is None or task.status in TERMINAL_FEEDBACK_STATUSES:
            return False

        if now_utc >= snapshot.end_time_utc:
            if task.status in {TaskStatus.PENDING, TaskStatus.IN_PROGRESS}:
                self.apply_guarded_status(
                    day,
                    task,
                    TaskStatus.AWAITING_FEEDBACK,
                    now_utc=now_utc,
                    connection=connection,
                )
                return True
            return False

        if task.status == TaskStatus.PENDING:
            self.apply_guarded_status(
                day,
                task,
                TaskStatus.IN_PROGRESS,
                now_utc=now_utc,
                connection=connection,
            )
            return True
        return False

    def handle_task_end(
        self,
        day: AutomationDay,
        snapshot: AutomationTaskSnapshot,
        *,
        now_utc: datetime,
        connection: Connection,
        allow_during_freeze_recovery: bool = False,
    ) -> bool:
        """Transition PENDING/IN_PROGRESS -> AWAITING_FEEDBACK and end schedule at last task end."""
        if day.frozen_at is not None:
            return False
        if not allow_during_freeze_recovery and now_utc >= day.cutoff_utc:
            return False

        changed = False
        task = self.task_repository.get_by_id(snapshot.task_id, connection)
        if task is not None and task.status in {
            TaskStatus.PENDING,
            TaskStatus.IN_PROGRESS,
        }:
            self.apply_guarded_status(
                day,
                task,
                TaskStatus.AWAITING_FEEDBACK,
                now_utc=now_utc,
                connection=connection,
                allow_during_freeze_recovery=allow_during_freeze_recovery,
            )
            changed = True

        if now_utc >= day.last_task_end_utc or snapshot.end_time_utc >= day.last_task_end_utc:
            sched = self.schedule_repository.get_by_date(day.local_date, connection)
            if (
                sched is not None
                and sched.id == day.schedule_id
                and sched.status == ScheduleStatus.CONFIRMED
            ):
                self.schedule_repository.mark_ended(
                    day.local_date,
                    day.schedule_id,
                    connection=connection,
                )
                changed = True

        return changed

    def handle_day_cutoff(
        self,
        day: AutomationDay,
        *,
        now_utc: datetime,
        connection: Connection,
    ) -> AutomationDay:
        """Apply missed lifecycle transitions up to cutoff (preserving feedback), then freeze day."""
        if day.frozen_at is not None:
            return day

        snapshots = self.automation_repository.get_tasks_for_schedule(
            day.schedule_id, connection
        )
        for snap in snapshots:
            if snap.end_time_utc <= day.cutoff_utc:
                self.handle_task_end(
                    day,
                    snap,
                    now_utc=now_utc,
                    connection=connection,
                    allow_during_freeze_recovery=True,
                )

        sched = self.schedule_repository.get_by_date(day.local_date, connection)
        if (
            sched is not None
            and sched.id == day.schedule_id
            and sched.status == ScheduleStatus.CONFIRMED
        ):
            self.schedule_repository.mark_ended(
                day.local_date,
                day.schedule_id,
                connection=connection,
            )

        # Skip any still-pending events (such as stale reminders or final feedback requests)
        pending_events: list[AutomationEvent] = [
            ev
            for ev in self.automation_repository.get_events_for_schedule(
                day.schedule_id, connection
            )
            if ev.state.value == "pending" and ev.event_kind.value != "DAY_CUTOFF"
        ]
        for ev in pending_events:
            connection.execute(
                """
                UPDATE automation_events
                SET
                    state = 'skipped',
                    processed_at_utc = ?,
                    error_code = 'CUTOFF_EXCEEDED',
                    error_detail = 'Day cutoff reached before event execution.'
                WHERE id = ? AND state = 'pending'
                """,
                (now_utc.isoformat(), ev.id),
            )

        frozen_day, _ = self.automation_repository.freeze_day(
            day.schedule_id,
            now_utc,
            reason="day_cutoff",
            connection=connection,
        )
        if self.feedback_repository is not None:
            self.feedback_repository.mark_pending_inbound_late_for_schedule(
                day.schedule_id,
                now_utc=now_utc,
                connection=connection,
            )
        return frozen_day
