"""Schedule orchestration service with persisted window, atomic rollback, and approval."""

from __future__ import annotations

from datetime import date, time
from pathlib import Path
from typing import TYPE_CHECKING

from core.errors import (
    MissingInformationError,
    ScheduleLockedError,
    StaleDraftError,
    ValidationError,
)
from database.connection import read_connection, write_connection
from models.schedule import (
    PlanningDay,
    Schedule,
    ScheduleRequest,
    ScheduleStatus,
)
from repositories.automation_repository import AutomationRepository
from repositories.planning_repository import PlanningRepository
from repositories.receipt_repository import ReceiptRepository, canonical_request_hash
from repositories.schedule_repository import ScheduleRepository
from repositories.task_repository import TaskRepository
from services.scheduling_engine import SchedulingEngine, build_preferred_slots_from_tasks
from utils.clock import Clock, SystemClock, format_utc_iso, local_date_time_to_utc
from utils.time_parser import format_time_hhmm, parse_time

if TYPE_CHECKING:
    from services.automation_service import AutomationService


class ScheduleService:
    def __init__(
        self,
        repository: ScheduleRepository | None = None,
        engine: SchedulingEngine | None = None,
        *,
        task_repository: TaskRepository | None = None,
        planning_repository: PlanningRepository | None = None,
        receipt_repository: ReceiptRepository | None = None,
        automation_repository: AutomationRepository | None = None,
        automation_service: AutomationService | None = None,
        clock: Clock | None = None,
        db_path: Path | str | None = None,
    ):
        self.db_path = db_path or (repository.db_path if repository else None)
        self.repository = repository or ScheduleRepository(db_path=self.db_path)
        self.engine = engine or SchedulingEngine()
        self.task_repository = task_repository or TaskRepository(db_path=self.db_path)
        self.planning_repository = planning_repository or PlanningRepository(db_path=self.db_path)
        self.receipt_repository = receipt_repository or ReceiptRepository(db_path=self.db_path)
        self.automation_repository = automation_repository or AutomationRepository(
            db_path=self.db_path
        )
        self.automation_service = automation_service
        self.clock = clock or SystemClock()

    def _resolve_window_endpoints(
        self,
        start_time: str | time | None,
        end_time: str | time | None,
        today: date,
    ) -> tuple[time, time, Schedule | None]:
        parsed_start = (
            parse_time(start_time)
            if start_time is not None and start_time != ""
            else None
        )
        parsed_end = (
            parse_time(end_time)
            if end_time is not None and end_time != ""
            else None
        )

        with read_connection(self.db_path) as conn:
            existing_sched = self.repository.get_by_date(today, conn)
            persisted_day = self.planning_repository.get_window(today, conn)

        if existing_sched is not None and existing_sched.status != ScheduleStatus.DRAFT:
            raise ScheduleLockedError("Today's schedule is already confirmed and locked.")

        if parsed_start is None:
            if persisted_day and persisted_day.start_time is not None:
                parsed_start = persisted_day.start_time
            elif existing_sched is not None:
                parsed_start = existing_sched.start_time

        if parsed_end is None:
            if persisted_day and persisted_day.end_time is not None:
                parsed_end = persisted_day.end_time
            elif existing_sched is not None:
                parsed_end = existing_sched.end_time

        missing: list[str] = []
        if parsed_start is None:
            missing.append("start_time")
        if parsed_end is None:
            missing.append("end_time")
        if missing:
            raise MissingInformationError(
                "Please specify your available time window ("
                + " and ".join(missing)
                + ").",
                details={"missing": missing},
            )

        assert parsed_start is not None and parsed_end is not None
        if parsed_start >= parsed_end:
            raise ValidationError("End time must be after start time.")

        return parsed_start, parsed_end, existing_sched

    def create_schedule(
        self,
        start_time: str | time | None = None,
        end_time: str | time | None = None,
        *,
        operation_id: str | None = None,
    ) -> tuple[Schedule, bool]:
        """Generate or replace today's draft schedule using canonical persisted task preferences.

        Returns (schedule, changed).
        """
        today = self.clock.today()
        now_utc = self.clock.now_utc()

        resolved_start, resolved_end, existing_snapshot = self._resolve_window_endpoints(
            start_time, end_time, today
        )

        req_hash = canonical_request_hash(
            {
                "op": "create_schedule",
                "date": today.isoformat(),
                "start_time": format_time_hhmm(resolved_start),
                "end_time": format_time_hhmm(resolved_end),
            }
        )

        # If no existing draft exists, persist the valid planning window independently first
        # so a subsequent allocation failure still preserves the user's stated window.
        if existing_snapshot is None:
            with write_connection(self.db_path) as window_conn:
                if operation_id:
                    replay = self.receipt_repository.check_replay(
                        operation_id, req_hash, window_conn
                    )
                    if replay is not None:
                        return Schedule.model_validate(replay["schedule"]), bool(
                            replay.get("changed", True)
                        )
                self.planning_repository.upsert_window(
                    today,
                    resolved_start,
                    resolved_end,
                    updated_at=now_utc,
                    connection=window_conn,
                )

        # Second / atomic write transaction for draft creation (and window update when replacing draft)
        with write_connection(self.db_path) as connection:
            if operation_id:
                replay = self.receipt_repository.check_replay(
                    operation_id, req_hash, connection
                )
                if replay is not None:
                    return Schedule.model_validate(replay["schedule"]), bool(
                        replay.get("changed", True)
                    )

            existing = self.repository.get_by_date(today, connection)
            if existing is not None and existing.status != ScheduleStatus.DRAFT:
                raise ScheduleLockedError("Today's schedule is already confirmed and locked.")

            tasks = self.task_repository.get_by_date(today, connection)
            preferred_slots = build_preferred_slots_from_tasks(tasks)

            request = ScheduleRequest(
                start_time=resolved_start,
                end_time=resolved_end,
                preferred_slots=preferred_slots,
            )

            scheduled_tasks = self.engine.allocate(tasks, request)

            # Reuse existing draft ID if generated schedule is identical and not legacy_unverified.
            if (
                existing is not None
                and not existing.legacy_unverified
                and existing.start_time == resolved_start
                and existing.end_time == resolved_end
                and existing.preferred_slots == preferred_slots
                and existing.tasks == scheduled_tasks
            ):
                if operation_id:
                    self.receipt_repository.save_receipt(
                        operation_id=operation_id,
                        operation_type="create_schedule",
                        request_hash=req_hash,
                        schedule_date=today,
                        status="no_op",
                        result_dict={
                            "schedule": existing.model_dump(mode="json"),
                            "changed": False,
                        },
                        created_at=now_utc,
                        connection=connection,
                    )
                return existing, False

            self.planning_repository.upsert_window(
                today,
                resolved_start,
                resolved_end,
                updated_at=now_utc,
                connection=connection,
            )

            new_schedule = Schedule(
                schedule_date=today,
                start_time=resolved_start,
                end_time=resolved_end,
                preferred_slots=preferred_slots,
                tasks=scheduled_tasks,
                created_at=now_utc,
            )

            saved = self.repository.save_draft(
                new_schedule,
                connection,
                legacy_unverified=False,
            )

            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="create_schedule",
                    request_hash=req_hash,
                    schedule_date=today,
                    status="ok",
                    result_dict={
                        "schedule": saved.model_dump(mode="json"),
                        "changed": True,
                    },
                    created_at=now_utc,
                    connection=connection,
                )
            return saved, True

    def get_schedule(self) -> Schedule | None:
        return self.repository.get_by_date(self.clock.today())

    def get_planning_window(self) -> PlanningDay | None:
        return self.planning_repository.get_window(self.clock.today())

    def confirm_schedule(
        self,
        schedule_id: str,
        *,
        expected_date: date | None = None,
        operation_id: str | None = None,
        enroll_automation: bool | None = None,
    ) -> tuple[Schedule, bool]:
        """Confirm a reviewed draft schedule; optionally enroll automation atomically."""
        today = expected_date or self.clock.today()
        if today != self.clock.today():
            raise StaleDraftError(
                "This schedule belongs to a previous day and can no longer be confirmed."
            )

        if enroll_automation is None:
            should_enroll = (
                self.automation_service is not None
                and self.automation_service.should_auto_enroll_on_confirm()
            )
        else:
            should_enroll = bool(enroll_automation)

        now_utc = self.clock.now_utc()
        hash_payload = {
            "op": "confirm_schedule",
            "date": today.isoformat(),
            "schedule_id": schedule_id,
        }
        if should_enroll:
            hash_payload["enroll_automation"] = True
        req_hash = canonical_request_hash(hash_payload)

        with write_connection(self.db_path) as connection:
            if operation_id:
                replay = self.receipt_repository.check_replay(
                    operation_id, req_hash, connection
                )
                if replay is not None:
                    return Schedule.model_validate(replay["schedule"]), bool(
                        replay.get("already_confirmed", False)
                    )

            existing = self.repository.get_by_date(today, connection)
            if existing is not None and existing.status == ScheduleStatus.DRAFT:
                # Verify draft snapshot matches current canonical tasks before confirming
                current_tasks = self.task_repository.get_by_date(today, connection)
                expected_by_id = {t.id: t for t in current_tasks}
                draft_by_id = {t.task_id: t for t in existing.tasks}
                if set(expected_by_id.keys()) != set(draft_by_id.keys()):
                    raise StaleDraftError(
                        "Your tasks changed after this draft was generated. Regenerate the schedule before confirming."
                    )
                for tid, task in expected_by_id.items():
                    dtask = draft_by_id[tid]
                    if (
                        dtask.task_name != task.name
                        or dtask.duration_minutes != task.duration_minutes
                    ):
                        raise StaleDraftError(
                            "Task details changed after this draft was generated. Regenerate before confirming."
                        )
                    if task.preferred_start_time is not None:
                        if not dtask.is_preferred or dtask.start_time != task.preferred_start_time:
                            raise StaleDraftError(
                                "Task preferences changed after this draft was generated. Regenerate before confirming."
                            )
                    elif dtask.is_preferred:
                        raise StaleDraftError(
                            "Task preferences changed after this draft was generated. Regenerate before confirming."
                        )

            confirmed, already_confirmed = self.repository.confirm(
                today,
                schedule_id,
                confirmed_at=now_utc,
                connection=connection,
            )

            if should_enroll:
                from services.automation_service import AutomationService

                auto_svc = self.automation_service or AutomationService(
                    automation_repository=self.automation_repository,
                    schedule_repository=self.repository,
                    receipt_repository=self.receipt_repository,
                    clock=self.clock,
                    db_path=self.db_path,
                )
                auto_svc.activate_schedule_in_txn(
                    confirmed,
                    connection=connection,
                    now_utc=now_utc,
                )

            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="confirm_schedule",
                    request_hash=req_hash,
                    schedule_date=today,
                    status="ok",
                    result_dict={
                        "schedule": confirmed.model_dump(mode="json"),
                        "already_confirmed": already_confirmed,
                    },
                    created_at=now_utc,
                    connection=connection,
                )
            return confirmed, already_confirmed

    def get_confirmed_schedule_for_phase4(
        self,
        schedule_date: date | None = None,
    ) -> dict | None:
        """Read-only Phase 4 handoff API returning confirmed schedule + UTC times (frozen if enrolled)."""
        target_date = schedule_date or self.clock.today()
        with read_connection(self.db_path) as conn:
            schedule = self.repository.get_by_date(target_date, conn)
            if schedule is None or schedule.status != ScheduleStatus.CONFIRMED:
                return None

            activated_day = self.automation_repository.get_day_by_schedule_id(
                schedule.id, conn
            )
            if activated_day is not None:
                snapshots = self.automation_repository.get_tasks_for_schedule(
                    schedule.id, conn
                )
                return {
                    "schedule_id": schedule.id,
                    "schedule_date": schedule.schedule_date.isoformat(),
                    "timezone": activated_day.timezone,
                    "confirmed_at_utc": (
                        format_utc_iso(schedule.confirmed_at)
                        if schedule.confirmed_at
                        else None
                    ),
                    "tasks": [
                        {
                            "task_id": snap.task_id,
                            "task_name": snap.task_name,
                            "start_time_local": format_time_hhmm(snap.start_time_local),
                            "end_time_local": format_time_hhmm(snap.end_time_local),
                            "start_time_utc": format_utc_iso(snap.start_time_utc),
                            "end_time_utc": format_utc_iso(snap.end_time_utc),
                            "duration_minutes": snap.duration_minutes,
                            "is_preferred": snap.is_preferred,
                        }
                        for snap in snapshots
                    ],
                }

        tz_name = self.clock.timezone_name
        return {
            "schedule_id": schedule.id,
            "schedule_date": schedule.schedule_date.isoformat(),
            "timezone": tz_name,
            "confirmed_at_utc": (
                schedule.confirmed_at.isoformat() if schedule.confirmed_at else None
            ),
            "tasks": [
                {
                    "task_id": item.task_id,
                    "task_name": item.task_name,
                    "start_time_local": format_time_hhmm(item.start_time),
                    "end_time_local": format_time_hhmm(item.end_time),
                    "start_time_utc": local_date_time_to_utc(
                        schedule.schedule_date, item.start_time, tz_name
                    ).isoformat(),
                    "end_time_utc": local_date_time_to_utc(
                        schedule.schedule_date, item.end_time, tz_name
                    ).isoformat(),
                    "duration_minutes": item.duration_minutes,
                    "is_preferred": item.is_preferred,
                }
                for item in schedule.tasks
            ],
        }

    def get_activated_schedule_snapshot(
        self,
        schedule_date: date | None = None,
    ) -> dict | None:
        """Return confirmed or ended activated schedule snapshot from frozen automation tables."""
        target_date = schedule_date or self.clock.today()
        with read_connection(self.db_path) as conn:
            day = self.automation_repository.get_day_by_date(target_date, conn)
            if day is None:
                return None
            schedule = self.repository.get_by_date(target_date, conn)
            if schedule is None or schedule.status not in {
                ScheduleStatus.CONFIRMED,
                ScheduleStatus.ENDED,
            }:
                return None
            snapshots = self.automation_repository.get_tasks_for_schedule(
                day.schedule_id, conn
            )
            return {
                "schedule_id": day.schedule_id,
                "schedule_date": day.local_date.isoformat(),
                "status": schedule.status.value,
                "timezone": day.timezone,
                "cutoff_utc": format_utc_iso(day.cutoff_utc),
                "frozen_at_utc": (
                    format_utc_iso(day.frozen_at) if day.frozen_at else None
                ),
                "feature_level": day.feature_level,
                "transport_mode": day.transport_mode.value,
                "tasks": [
                    {
                        "task_id": snap.task_id,
                        "task_name": snap.task_name,
                        "start_time_local": format_time_hhmm(snap.start_time_local),
                        "end_time_local": format_time_hhmm(snap.end_time_local),
                        "start_time_utc": format_utc_iso(snap.start_time_utc),
                        "end_time_utc": format_utc_iso(snap.end_time_utc),
                        "duration_minutes": snap.duration_minutes,
                        "is_preferred": snap.is_preferred,
                    }
                    for snap in snapshots
                ],
            }
