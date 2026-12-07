"""Automation enrollment, snapshot creation, and operational status service (Phase 4)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from typing import Any
from uuid import uuid4

from config import AutomationSettings
from core.errors import (
    AutomationConfigError,
    CutoffExceededError,
    ErrorCode,
    NotFoundError,
    ScheduleLockedError,
    StaleDraftError,
    TimeParseError,
    ValidationError,
)
from database.connection import read_connection, write_connection
from integrations.gmail_auth import check_gmail_auth_status
from models.automation import (
    EVENT_PRIORITIES,
    AutomationDay,
    AutomationEvent,
    AutomationEventKind,
    AutomationTaskSnapshot,
    TransportMode,
    WorkerHealth,
    WorkerLease,
)
from models.schedule import Schedule, ScheduleStatus
from repositories.automation_repository import AutomationRepository
from repositories.feedback_repository import FeedbackRepository
from repositories.mail_repository import MailRepository
from repositories.receipt_repository import ReceiptRepository, canonical_request_hash
from repositories.report_repository import ReportRepository
from repositories.schedule_repository import ScheduleRepository
from utils.clock import Clock, SystemClock, day_cutoff_utc, local_date_time_to_utc


class AutomationService:
    def __init__(
        self,
        *,
        automation_repository: AutomationRepository | None = None,
        mail_repository: MailRepository | None = None,
        schedule_repository: ScheduleRepository | None = None,
        receipt_repository: ReceiptRepository | None = None,
        feedback_repository: FeedbackRepository | None = None,
        report_repository: ReportRepository | None = None,
        settings: AutomationSettings | None = None,
        clock: Clock | None = None,
        db_path: Path | str | None = None,
    ):
        self.db_path = db_path or (
            automation_repository.db_path if automation_repository else None
        )
        self.automation_repository = automation_repository or AutomationRepository(
            db_path=self.db_path
        )
        self.mail_repository = mail_repository or MailRepository(db_path=self.db_path)
        self.schedule_repository = schedule_repository or ScheduleRepository(
            db_path=self.db_path
        )
        self.receipt_repository = receipt_repository or ReceiptRepository(
            db_path=self.db_path
        )
        self.feedback_repository = feedback_repository or FeedbackRepository(
            db_path=self.db_path
        )
        self.report_repository = report_repository or ReportRepository(
            db_path=self.db_path
        )
        self.clock = clock or SystemClock()
        self._explicit_settings = settings

    def get_settings(self) -> AutomationSettings:
        if self._explicit_settings is not None:
            return self._explicit_settings
        return AutomationSettings.from_env(db_path=self.db_path)

    def should_auto_enroll_on_confirm(self) -> bool:
        try:
            return self.get_settings().automation_enabled
        except ValueError:
            return False

    def activate_schedule_in_txn(
        self,
        schedule: Schedule,
        *,
        connection: Connection,
        now_utc: datetime | None = None,
        settings: AutomationSettings | None = None,
    ) -> tuple[AutomationDay, bool]:
        """Atomically enroll a confirmed today schedule inside an active write transaction."""
        effective_settings = settings or self.get_settings()
        effective_now = now_utc or self.clock.now_utc()

        if not effective_settings.automation_enabled:
            raise AutomationConfigError(
                "Reminder automation is disabled (AUTOMATION_ENABLED=false)."
            )

        if schedule.schedule_date != self.clock.today():
            raise StaleDraftError(
                "Historical or non-today schedules cannot be enrolled in automation."
            )

        if schedule.status != ScheduleStatus.CONFIRMED:
            raise ScheduleLockedError(
                "Only a confirmed today schedule can be activated for automation."
            )

        if not schedule.tasks:
            raise ValidationError("Cannot activate automation for an empty schedule.")

        try:
            sender_account, recipient_email = effective_settings.validate_for_activation()
        except ValueError as exc:
            raise AutomationConfigError(str(exc)) from exc

        tz_name = effective_settings.timezone_name
        try:
            cutoff_utc = day_cutoff_utc(schedule.schedule_date, tz_name)
        except ValueError as exc:
            raise TimeParseError(str(exc)) from exc

        if effective_now >= cutoff_utc:
            raise CutoffExceededError(
                "Cannot activate automation at or after the 23:59 local cutoff."
            )

        existing = self.automation_repository.get_day_by_schedule_id(
            schedule.id, connection
        )
        if existing is not None:
            if existing.transport_mode.value != effective_settings.mail_transport:
                raise AutomationConfigError(
                    f"Activated schedule already uses {existing.transport_mode.value!r} "
                    f"transport and cannot switch to {effective_settings.mail_transport!r}."
                )
            return existing, False

        existing_date = self.automation_repository.get_day_by_date(
            schedule.schedule_date, connection
        )
        if existing_date is not None and existing_date.schedule_id != schedule.id:
            raise ScheduleLockedError(
                "Another schedule is already enrolled in automation for today."
            )

        snapshots: list[AutomationTaskSnapshot] = []
        events: list[AutomationEvent] = []
        last_task_end_utc: datetime | None = None

        for idx, item in enumerate(schedule.tasks):
            try:
                start_utc = local_date_time_to_utc(
                    schedule.schedule_date,
                    item.start_time,
                    tz_name,
                    reject_ambiguous_dst=True,
                )
                end_utc = local_date_time_to_utc(
                    schedule.schedule_date,
                    item.end_time,
                    tz_name,
                    reject_ambiguous_dst=True,
                )
            except ValueError as exc:
                raise TimeParseError(str(exc)) from exc

            if last_task_end_utc is None or end_utc > last_task_end_utc:
                last_task_end_utc = end_utc

            snapshots.append(
                AutomationTaskSnapshot(
                    id=str(uuid4()),
                    schedule_id=schedule.id,
                    task_id=item.task_id,
                    task_order=idx,
                    task_name=item.task_name,
                    duration_minutes=item.duration_minutes,
                    start_time_local=item.start_time,
                    end_time_local=item.end_time,
                    start_time_utc=start_utc,
                    end_time_utc=end_utc,
                    is_preferred=item.is_preferred,
                )
            )

            events.append(
                AutomationEvent(
                    event_key=f"{schedule.id}:REMINDER:{item.task_id}",
                    schedule_id=schedule.id,
                    local_date=schedule.schedule_date,
                    task_id=item.task_id,
                    event_kind=AutomationEventKind.REMINDER,
                    due_at_utc=start_utc - timedelta(minutes=10),
                    priority=EVENT_PRIORITIES[AutomationEventKind.REMINDER],
                )
            )
            events.append(
                AutomationEvent(
                    event_key=f"{schedule.id}:TASK_START:{item.task_id}",
                    schedule_id=schedule.id,
                    local_date=schedule.schedule_date,
                    task_id=item.task_id,
                    event_kind=AutomationEventKind.TASK_START,
                    due_at_utc=start_utc,
                    priority=EVENT_PRIORITIES[AutomationEventKind.TASK_START],
                )
            )
            events.append(
                AutomationEvent(
                    event_key=f"{schedule.id}:TASK_END:{item.task_id}",
                    schedule_id=schedule.id,
                    local_date=schedule.schedule_date,
                    task_id=item.task_id,
                    event_kind=AutomationEventKind.TASK_END,
                    due_at_utc=end_utc,
                    priority=EVENT_PRIORITIES[AutomationEventKind.TASK_END],
                )
            )

        assert last_task_end_utc is not None
        events.append(
            AutomationEvent(
                event_key=f"{schedule.id}:FINAL_FEEDBACK_REQUEST:day",
                schedule_id=schedule.id,
                local_date=schedule.schedule_date,
                task_id=None,
                event_kind=AutomationEventKind.FINAL_FEEDBACK_REQUEST,
                due_at_utc=last_task_end_utc,
                priority=EVENT_PRIORITIES[AutomationEventKind.FINAL_FEEDBACK_REQUEST],
            )
        )
        events.append(
            AutomationEvent(
                event_key=f"{schedule.id}:DAY_CUTOFF:day",
                schedule_id=schedule.id,
                local_date=schedule.schedule_date,
                task_id=None,
                event_kind=AutomationEventKind.DAY_CUTOFF,
                due_at_utc=cutoff_utc,
                priority=EVENT_PRIORITIES[AutomationEventKind.DAY_CUTOFF],
            )
        )

        marker = f"PDAY-{schedule.schedule_date.strftime('%Y%m%d')}-{schedule.id[:8]}"
        day = AutomationDay(
            schedule_id=schedule.id,
            local_date=schedule.schedule_date,
            timezone=tz_name,
            activated_at=effective_now,
            cutoff_utc=cutoff_utc,
            last_task_end_utc=last_task_end_utc,
            transport_mode=TransportMode(effective_settings.mail_transport),
            sender_account=sender_account,
            recipient_email=recipient_email,
            feature_level=effective_settings.feature_level,
            correlation_marker=marker,
        )
        saved = self.automation_repository.create_activation(
            day, snapshots, events, connection=connection
        )
        return saved, True

    def activate_confirmed_today(
        self,
        *,
        operation_id: str | None = None,
    ) -> tuple[AutomationDay, bool]:
        """Explicit trusted activation for today's already-confirmed schedule."""
        today = self.clock.today()
        now_utc = self.clock.now_utc()
        settings = self.get_settings()

        req_hash = canonical_request_hash(
            {
                "op": "activate_confirmed_today",
                "date": today.isoformat(),
                "transport": settings.mail_transport,
            }
        )

        with write_connection(self.db_path) as connection:
            if operation_id:
                replay = self.receipt_repository.check_replay(
                    operation_id, req_hash, connection
                )
                if replay is not None:
                    return AutomationDay.model_validate(replay["day"]), bool(
                        replay.get("created", False)
                    )

            schedule = self.schedule_repository.get_by_date(today, connection)
            if schedule is None:
                raise NotFoundError(
                    "No schedule exists for today to activate.",
                    code=ErrorCode.SCHEDULE_NOT_FOUND,
                )

            day, created = self.activate_schedule_in_txn(
                schedule,
                connection=connection,
                now_utc=now_utc,
                settings=settings,
            )

            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="activate_confirmed_today",
                    request_hash=req_hash,
                    schedule_date=today,
                    status="ok" if created else "no_op",
                    result_dict={
                        "day": day.model_dump(mode="json"),
                        "created": created,
                    },
                    created_at=now_utc,
                    connection=connection,
                )
            return day, created

    def get_today_overview(self, target_date: date | None = None) -> dict[str, Any]:
        """Read-only status summary for UI/CLI operational visibility."""
        day_date = target_date or self.clock.today()
        settings = self.get_settings()
        with read_connection(self.db_path) as conn:
            day = self.automation_repository.get_day_by_date(day_date, conn)
            snapshots = (
                self.automation_repository.get_tasks_for_schedule(day.schedule_id, conn)
                if day is not None
                else []
            )
            events = (
                self.automation_repository.get_events_for_schedule(day.schedule_id, conn)
                if day is not None
                else []
            )
            outbox = (
                self.mail_repository.list_for_schedule(day.schedule_id, conn)
                if day is not None
                else []
            )
            unknown_items = self.mail_repository.list_unknown(limit=20, connection=conn)
            health = self.automation_repository.get_health(conn)
            lease = self.automation_repository.get_lease(conn)
            inbound_messages = (
                self.feedback_repository.list_inbound_for_schedule(day.schedule_id, conn)
                if day is not None
                else []
            )
            feedback_events = (
                self.feedback_repository.list_audit_events_for_schedule(
                    day.schedule_id, conn
                )
                if day is not None
                else []
            )
            db_llm_consent = self.feedback_repository.get_email_llm_consent(conn)
            daily_report = (
                self.report_repository.get_daily_report(day.schedule_id, conn)
                if day is not None
                else None
            )
            report_versions = (
                self.report_repository.list_versions(day.schedule_id, conn)
                if day is not None
                else []
            )
            db_report_llm_consent = self.report_repository.get_report_llm_consent(conn)

        effective_llm_consent = (
            db_llm_consent if db_llm_consent is not None else settings.email_llm_enabled
        )
        effective_report_llm_consent = (
            db_report_llm_consent
            if db_report_llm_consent is not None
            else settings.report_llm_enabled
        )

        mismatches: list[str] = []
        if health is not None:
            if (
                health.database_path_hint
                and Path(health.database_path_hint).resolve()
                != settings.database_path.resolve()
            ):
                mismatches.append(
                    f"Worker DB path ({health.database_path_hint}) differs from app DB ({settings.database_path})."
                )
            if health.timezone_name and health.timezone_name != settings.timezone_name:
                mismatches.append(
                    f"Worker timezone ({health.timezone_name}) differs from app timezone ({settings.timezone_name})."
                )
            if (
                health.transport_mode
                and health.transport_mode != settings.mail_transport
            ):
                mismatches.append(
                    f"Worker transport ({health.transport_mode}) differs from app config ({settings.mail_transport})."
                )
        if day is not None and day.transport_mode.value != settings.mail_transport:
            mismatches.append(
                f"Today's activated schedule uses {day.transport_mode.value} transport, "
                f"while current config is {settings.mail_transport}."
            )

        gmail_auth = (
            check_gmail_auth_status(settings)
            if settings.mail_transport == "gmail"
            else {"ready": True, "code": "OK", "message": "Fake transport active (no Gmail OAuth needed)."}
        )

        return {
            "settings": settings,
            "day": day,
            "snapshots": snapshots,
            "events": events,
            "outbox": outbox,
            "unknown_outbox": unknown_items,
            "health": health,
            "lease": lease,
            "mismatches": mismatches,
            "gmail_auth": gmail_auth,
            "inbound_messages": inbound_messages,
            "feedback_events": feedback_events,
            "email_llm_consent_db": db_llm_consent,
            "email_llm_enabled_effective": effective_llm_consent,
            "daily_report": daily_report,
            "report_versions": report_versions,
            "report_llm_consent_db": db_report_llm_consent,
            "report_llm_enabled_effective": effective_report_llm_consent,
        }
