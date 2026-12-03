"""Task application service with shared transactions, preference edits, and draft policy."""

from __future__ import annotations

from datetime import time
from pathlib import Path
from sqlite3 import Connection

from core.errors import (
    AmbiguousEntityError,
    ErrorCode,
    NotFoundError,
    ScheduleLockedError,
    ValidationError,
)
from database.connection import write_connection
from models.schedule import Schedule, ScheduleRequest, ScheduleStatus
from models.task import DraftImpact, Task, TaskCreate, TaskMutationResult, TaskStatus
from repositories.planning_repository import PlanningRepository
from repositories.receipt_repository import ReceiptRepository, canonical_request_hash
from repositories.schedule_repository import ScheduleRepository
from repositories.task_repository import TaskRepository
from services.scheduling_engine import SchedulingEngine, build_preferred_slots_from_tasks
from utils.clock import Clock, SystemClock
from utils.time_parser import format_time_12h, format_time_hhmm, parse_time


class TaskService:
    def __init__(
        self,
        repository: TaskRepository | None = None,
        *,
        schedule_repository: ScheduleRepository | None = None,
        planning_repository: PlanningRepository | None = None,
        receipt_repository: ReceiptRepository | None = None,
        engine: SchedulingEngine | None = None,
        clock: Clock | None = None,
        db_path: Path | str | None = None,
    ):
        self.db_path = db_path or (repository.db_path if repository else None)
        self.repository = repository or TaskRepository(db_path=self.db_path)
        self.schedule_repository = schedule_repository or ScheduleRepository(db_path=self.db_path)
        self.planning_repository = planning_repository or PlanningRepository(db_path=self.db_path)
        self.receipt_repository = receipt_repository or ReceiptRepository(db_path=self.db_path)
        self.engine = engine or SchedulingEngine()
        self.clock = clock or SystemClock()

    def _ensure_unlocked(self, connection: Connection) -> Schedule | None:
        today = self.clock.today()
        existing = self.schedule_repository.get_by_date(today, connection)
        if existing is not None and existing.status != ScheduleStatus.DRAFT:
            raise ScheduleLockedError(
                "Today's schedule is confirmed and locked. Tasks cannot be added, modified, or deleted."
            )
        return existing

    def _get_editable_task(self, task_id: str, connection: Connection) -> Task:
        task = self.repository.get_by_id(task_id, connection)
        if task is None:
            raise NotFoundError("Task not found.", code=ErrorCode.TASK_NOT_FOUND)
        if task.task_date != self.clock.today():
            raise ValidationError("Only today's tasks can be modified.")
        if task.status != TaskStatus.PENDING:
            raise ValidationError("Only pending tasks can be modified.")
        return task

    def _regenerate_draft_in_tx(
        self,
        existing_draft: Schedule,
        connection: Connection,
    ) -> Schedule:
        today = self.clock.today()
        window = self.planning_repository.get_window(today, connection)
        win_start = window.start_time if window and window.start_time else existing_draft.start_time
        win_end = window.end_time if window and window.end_time else existing_draft.end_time

        tasks = self.repository.get_by_date(today, connection)
        preferred_slots = build_preferred_slots_from_tasks(tasks)
        request = ScheduleRequest(
            start_time=win_start,
            end_time=win_end,
            preferred_slots=preferred_slots,
        )
        scheduled_tasks = self.engine.allocate(tasks, request)
        new_draft = Schedule(
            schedule_date=today,
            start_time=win_start,
            end_time=win_end,
            preferred_slots=preferred_slots,
            tasks=scheduled_tasks,
            created_at=self.clock.now_utc(),
        )
        return self.schedule_repository.save_draft(
            new_draft,
            connection,
            legacy_unverified=False,
        )

    def add_task(
        self,
        name: str,
        duration_minutes: int,
        preferred_start_time: str | time | None = None,
        *,
        operation_id: str | None = None,
    ) -> TaskMutationResult:
        parsed_pref: time | None = None
        if preferred_start_time is not None and preferred_start_time != "":
            parsed_pref = parse_time(preferred_start_time)

        today = self.clock.today()
        now_utc = self.clock.now_utc()

        task_data = TaskCreate(
            name=name,
            duration_minutes=duration_minutes,
            task_date=today,
            preferred_start_time=parsed_pref,
        )

        req_hash = canonical_request_hash(
            {
                "op": "add_task",
                "date": today.isoformat(),
                "name": task_data.name,
                "duration_minutes": task_data.duration_minutes,
                "preferred_start_time": (
                    format_time_hhmm(parsed_pref) if parsed_pref else None
                ),
            }
        )

        with write_connection(self.db_path) as connection:
            if operation_id:
                replay = self.receipt_repository.check_replay(
                    operation_id, req_hash, connection
                )
                if replay is not None:
                    return TaskMutationResult.model_validate(replay)

            existing_schedule = self._ensure_unlocked(connection)
            had_draft = existing_schedule is not None

            task = Task(
                **task_data.model_dump(),
                created_at=now_utc,
                updated_at=now_utc,
            )
            self.repository.create(task, connection)

            impact = DraftImpact.INVALIDATED if had_draft else DraftImpact.UNCHANGED
            msg = f"Added '{task.name}' ({task.duration_minutes} min"
            if task.preferred_start_time is not None:
                msg += f", preferred at {format_time_12h(task.preferred_start_time)}"
            msg += ")."
            if had_draft:
                msg += " Your previous draft schedule was invalidated; regenerate the schedule to include this task."

            result = TaskMutationResult(
                task=task,
                changed=True,
                draft_impact=impact,
                message=msg,
            )

            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="add_task",
                    request_hash=req_hash,
                    schedule_date=today,
                    status="ok",
                    result_dict=result.model_dump(mode="json"),
                    created_at=now_utc,
                    connection=connection,
                )

            return result

    def add_tasks(
        self,
        items: list[dict],
        *,
        operation_id: str | None = None,
    ) -> TaskMutationResult:
        """Atomically add multiple tasks in one SQLite write transaction."""
        if not items:
            raise ValidationError("At least one task is required.")

        today = self.clock.today()
        now_utc = self.clock.now_utc()
        prepared: list[Task] = []
        normalized_payload: list[dict] = []

        for item in items:
            raw_pref = item.get("preferred_start_time")
            parsed_pref = (
                parse_time(raw_pref)
                if raw_pref is not None and raw_pref != ""
                else None
            )
            task_data = TaskCreate(
                name=item["name"],
                duration_minutes=item["duration_minutes"],
                task_date=today,
                preferred_start_time=parsed_pref,
            )
            prepared.append(
                Task(
                    **task_data.model_dump(),
                    created_at=now_utc,
                    updated_at=now_utc,
                )
            )
            normalized_payload.append(
                {
                    "name": task_data.name,
                    "duration_minutes": task_data.duration_minutes,
                    "preferred_start_time": (
                        format_time_hhmm(parsed_pref) if parsed_pref else None
                    ),
                }
            )

        req_hash = canonical_request_hash(
            {"op": "add_tasks", "date": today.isoformat(), "items": normalized_payload}
        )

        with write_connection(self.db_path) as connection:
            if operation_id:
                replay = self.receipt_repository.check_replay(
                    operation_id, req_hash, connection
                )
                if replay is not None:
                    return TaskMutationResult.model_validate(replay)

            existing_schedule = self._ensure_unlocked(connection)
            had_draft = existing_schedule is not None

            self.repository.create_many(prepared, connection)
            impact = DraftImpact.INVALIDATED if had_draft else DraftImpact.UNCHANGED
            names = ", ".join(t.name for t in prepared)
            msg = f"Added {len(prepared)} tasks: {names}."
            if had_draft:
                msg += " Your previous draft schedule was invalidated; regenerate to include the new tasks."

            result = TaskMutationResult(
                tasks=prepared,
                changed=True,
                draft_impact=impact,
                message=msg,
            )

            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="add_tasks",
                    request_hash=req_hash,
                    schedule_date=today,
                    status="ok",
                    result_dict=result.model_dump(mode="json"),
                    created_at=now_utc,
                    connection=connection,
                )
            return result

    def get_tasks(self) -> list[Task]:
        return self.repository.get_by_date(self.clock.today())

    def resolve_task(self, query_or_id: str) -> Task:
        needle = (query_or_id or "").strip()
        if not needle:
            raise ValidationError("Task name or ID is required.")
        tasks = self.get_tasks()
        for task in tasks:
            if task.id == needle:
                return task

        lowered = needle.lower()
        exact = [t for t in tasks if t.name.strip().lower() == lowered]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            raise AmbiguousEntityError(
                f"Multiple tasks match '{needle}'. Please clarify which one.",
                details={"matches": [t.name for t in exact]},
            )

        partial = [t for t in tasks if lowered in t.name.strip().lower()]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            raise AmbiguousEntityError(
                f"Multiple tasks match '{needle}': {', '.join(t.name for t in partial)}. Which one did you mean?",
                details={"matches": [t.name for t in partial]},
            )
        raise NotFoundError(
            f"No task matching '{needle}' was found for today.",
            code=ErrorCode.TASK_NOT_FOUND,
        )

    def update_task(
        self,
        task_id: str,
        name: str | None = None,
        duration_minutes: int | None = None,
        *,
        operation_id: str | None = None,
    ) -> TaskMutationResult:
        norm_name = name.strip() if isinstance(name, str) and name.strip() else None
        norm_dur = duration_minutes if duration_minutes not in (None, 0) else None
        if norm_name is None and norm_dur is None:
            raise ValidationError("Provide a new name or duration_minutes to update.")

        today = self.clock.today()
        now_utc = self.clock.now_utc()
        req_hash = canonical_request_hash(
            {
                "op": "update_task",
                "date": today.isoformat(),
                "task_id": task_id,
                "name": norm_name,
                "duration_minutes": norm_dur,
            }
        )

        with write_connection(self.db_path) as connection:
            if operation_id:
                replay = self.receipt_repository.check_replay(
                    operation_id, req_hash, connection
                )
                if replay is not None:
                    return TaskMutationResult.model_validate(replay)

            existing_schedule = self._ensure_unlocked(connection)
            task = self._get_editable_task(task_id, connection)

            new_name = norm_name if norm_name is not None else task.name
            new_dur = norm_dur if norm_dur is not None else task.duration_minutes

            if new_name == task.name and new_dur == task.duration_minutes:
                result = TaskMutationResult(
                    task=task,
                    changed=False,
                    draft_impact=DraftImpact.UNCHANGED,
                    message=f"'{task.name}' already has those exact values; no changes were made.",
                )
                if operation_id:
                    self.receipt_repository.save_receipt(
                        operation_id=operation_id,
                        operation_type="update_task",
                        request_hash=req_hash,
                        schedule_date=today,
                        status="no_op",
                        result_dict=result.model_dump(mode="json"),
                        created_at=now_utc,
                        connection=connection,
                    )
                return result

            updated_task = Task.model_validate(
                {
                    **task.model_dump(),
                    "name": new_name,
                    "duration_minutes": new_dur,
                    "updated_at": now_utc,
                }
            )
            self.repository.update(updated_task, connection)

            had_draft = existing_schedule is not None
            impact = DraftImpact.INVALIDATED if had_draft else DraftImpact.UNCHANGED
            msg = f"Updated '{updated_task.name}' ({updated_task.duration_minutes} min)."
            if had_draft:
                msg += " Your previous draft schedule was invalidated; regenerate the schedule when ready."

            result = TaskMutationResult(
                task=updated_task,
                changed=True,
                draft_impact=impact,
                message=msg,
            )
            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="update_task",
                    request_hash=req_hash,
                    schedule_date=today,
                    status="ok",
                    result_dict=result.model_dump(mode="json"),
                    created_at=now_utc,
                    connection=connection,
                )
            return result

    def set_preferred_slot(
        self,
        task_id: str,
        start_time: str | time,
        *,
        operation_id: str | None = None,
    ) -> TaskMutationResult:
        parsed_time = parse_time(start_time)
        today = self.clock.today()
        now_utc = self.clock.now_utc()
        req_hash = canonical_request_hash(
            {
                "op": "set_preferred_slot",
                "date": today.isoformat(),
                "task_id": task_id,
                "start_time": format_time_hhmm(parsed_time),
            }
        )

        with write_connection(self.db_path) as connection:
            if operation_id:
                replay = self.receipt_repository.check_replay(
                    operation_id, req_hash, connection
                )
                if replay is not None:
                    return TaskMutationResult.model_validate(replay)

            existing_draft = self._ensure_unlocked(connection)
            task = self._get_editable_task(task_id, connection)

            if task.preferred_start_time == parsed_time:
                result = TaskMutationResult(
                    task=task,
                    changed=False,
                    draft_impact=DraftImpact.UNCHANGED,
                    message=(
                        f"'{task.name}' is already scheduled with preferred start "
                        f"{format_time_12h(parsed_time)}."
                    ),
                )
                if operation_id:
                    self.receipt_repository.save_receipt(
                        operation_id=operation_id,
                        operation_type="set_preferred_slot",
                        request_hash=req_hash,
                        schedule_date=today,
                        status="no_op",
                        result_dict=result.model_dump(mode="json"),
                        created_at=now_utc,
                        connection=connection,
                    )
                return result

            updated_task = Task.model_validate(
                {
                    **task.model_dump(),
                    "preferred_start_time": parsed_time,
                    "updated_at": now_utc,
                }
            )
            self.repository.update(updated_task, connection)

            impact = DraftImpact.UNCHANGED
            new_schedule_id: str | None = None
            msg = f"Set preferred start time for '{updated_task.name}' to {format_time_12h(parsed_time)}."

            if existing_draft is not None:
                regenerated = self._regenerate_draft_in_tx(existing_draft, connection)
                impact = DraftImpact.REGENERATED
                new_schedule_id = regenerated.id
                msg += " Your draft schedule was updated accordingly."

            result = TaskMutationResult(
                task=updated_task,
                changed=True,
                draft_impact=impact,
                new_schedule_id=new_schedule_id,
                message=msg,
            )
            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="set_preferred_slot",
                    request_hash=req_hash,
                    schedule_date=today,
                    status="ok",
                    result_dict=result.model_dump(mode="json"),
                    created_at=now_utc,
                    connection=connection,
                )
            return result

    def remove_preferred_slot(
        self,
        task_id: str,
        *,
        operation_id: str | None = None,
    ) -> TaskMutationResult:
        today = self.clock.today()
        now_utc = self.clock.now_utc()
        req_hash = canonical_request_hash(
            {
                "op": "remove_preferred_slot",
                "date": today.isoformat(),
                "task_id": task_id,
            }
        )

        with write_connection(self.db_path) as connection:
            if operation_id:
                replay = self.receipt_repository.check_replay(
                    operation_id, req_hash, connection
                )
                if replay is not None:
                    return TaskMutationResult.model_validate(replay)

            existing_draft = self._ensure_unlocked(connection)
            task = self._get_editable_task(task_id, connection)

            if task.preferred_start_time is None:
                result = TaskMutationResult(
                    task=task,
                    changed=False,
                    draft_impact=DraftImpact.UNCHANGED,
                    message=f"'{task.name}' is already flexible (no preferred start time).",
                )
                if operation_id:
                    self.receipt_repository.save_receipt(
                        operation_id=operation_id,
                        operation_type="remove_preferred_slot",
                        request_hash=req_hash,
                        schedule_date=today,
                        status="no_op",
                        result_dict=result.model_dump(mode="json"),
                        created_at=now_utc,
                        connection=connection,
                    )
                return result

            updated_task = Task.model_validate(
                {
                    **task.model_dump(),
                    "preferred_start_time": None,
                    "updated_at": now_utc,
                }
            )
            self.repository.update(updated_task, connection)

            impact = DraftImpact.UNCHANGED
            new_schedule_id: str | None = None
            msg = f"Cleared preferred start time for '{updated_task.name}'; it is now flexible."

            if existing_draft is not None:
                regenerated = self._regenerate_draft_in_tx(existing_draft, connection)
                impact = DraftImpact.REGENERATED
                new_schedule_id = regenerated.id
                msg += " Your draft schedule was updated accordingly."

            result = TaskMutationResult(
                task=updated_task,
                changed=True,
                draft_impact=impact,
                new_schedule_id=new_schedule_id,
                message=msg,
            )
            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="remove_preferred_slot",
                    request_hash=req_hash,
                    schedule_date=today,
                    status="ok",
                    result_dict=result.model_dump(mode="json"),
                    created_at=now_utc,
                    connection=connection,
                )
            return result

    def delete_task(
        self,
        task_id: str,
        *,
        operation_id: str | None = None,
    ) -> TaskMutationResult:
        today = self.clock.today()
        now_utc = self.clock.now_utc()
        req_hash = canonical_request_hash(
            {"op": "delete_task", "date": today.isoformat(), "task_id": task_id}
        )

        with write_connection(self.db_path) as connection:
            if operation_id:
                replay = self.receipt_repository.check_replay(
                    operation_id, req_hash, connection
                )
                if replay is not None:
                    return TaskMutationResult.model_validate(replay)

            existing_schedule = self._ensure_unlocked(connection)
            task = self._get_editable_task(task_id, connection)
            deleted = self.repository.delete(task_id, connection)
            if not deleted:
                raise NotFoundError("Task not found.", code=ErrorCode.TASK_NOT_FOUND)

            had_draft = existing_schedule is not None
            impact = DraftImpact.INVALIDATED if had_draft else DraftImpact.UNCHANGED
            msg = f"Deleted '{task.name}'."
            if had_draft:
                msg += " Your previous draft schedule was invalidated; regenerate the schedule when ready."

            result = TaskMutationResult(
                deleted_task_id=task.id,
                deleted_task_name=task.name,
                changed=True,
                draft_impact=impact,
                message=msg,
            )
            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="delete_task",
                    request_hash=req_hash,
                    schedule_date=today,
                    status="ok",
                    result_dict=result.model_dump(mode="json"),
                    created_at=now_utc,
                    connection=connection,
                )
            return result
