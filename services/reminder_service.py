"""Template-driven reminder & final-request builder and outbox enqueue service (Phase 4)."""

from __future__ import annotations

import math
from datetime import datetime
from sqlite3 import Connection
from zoneinfo import ZoneInfo

from integrations.gmail_client import build_rfc_message_id, sanitize_body_text
from models.automation import (
    AutomationDay,
    AutomationEvent,
    AutomationTaskSnapshot,
    MailKind,
    MailOutboxItem,
)
from models.task import Task, TaskStatus
from repositories.automation_repository import AutomationRepository
from repositories.mail_repository import MailRepository
from repositories.task_repository import TaskRepository
from services.lifecycle_service import TERMINAL_FEEDBACK_STATUSES
from utils.time_parser import format_time_12h


def _safe_prose_text(value: str) -> str:
    """Strip unsafe control characters from user-provided task text."""
    cleaned = "".join(
        ch if (ch == " " or (ord(ch) >= 32 and ch != "\x7f")) else " "
        for ch in (value or "")
    )
    return " ".join(cleaned.split())


def _format_local_hhmm_12h(utc_dt: datetime, tz_name: str) -> str:
    local_dt = utc_dt.astimezone(ZoneInfo(tz_name))
    return local_dt.strftime("%I:%M %p")


def _status_label(
    snap: AutomationTaskSnapshot,
    task: Task | None,
    now_utc: datetime,
    tz_name: str,
) -> str:
    status = task.status if task is not None else TaskStatus.PENDING
    if status == TaskStatus.COMPLETED:
        return "Completed"
    if status == TaskStatus.PARTIALLY_COMPLETED:
        return "Partially completed"
    if status == TaskStatus.INCOMPLETE:
        return "Incomplete"
    if snap.start_time_utc <= now_utc < snap.end_time_utc:
        return f"In scheduled window (ends {format_time_12h(snap.end_time_local)})"
    if snap.end_time_utc <= now_utc:
        return "Ended — awaiting feedback"
    return f"Upcoming (starts {format_time_12h(snap.start_time_local)})"


def _level_disclosure(feature_level: int) -> str:
    if feature_level == 4:
        return (
            "Note: Automated email reply processing and daily productivity reporting "
            "are not active yet (scheduled for upcoming phases). Replies to this email "
            "will not automatically update task statuses or generate a daily report."
        )
    if feature_level == 5:
        return (
            "Note: Automated daily productivity reporting is not active yet. "
            "Reply naturally to share progress on ended tasks."
        )
    return "Reply naturally at any time before 11:59 PM local time to update task progress."


class ReminderService:
    def __init__(
        self,
        *,
        automation_repository: AutomationRepository,
        task_repository: TaskRepository,
        mail_repository: MailRepository,
    ):
        self.automation_repository = automation_repository
        self.task_repository = task_repository
        self.mail_repository = mail_repository

    def _load_snapshot_and_tasks(
        self,
        day: AutomationDay,
        connection: Connection,
    ) -> tuple[list[AutomationTaskSnapshot], dict[str, Task]]:
        snapshots = self.automation_repository.get_tasks_for_schedule(
            day.schedule_id, connection
        )
        tasks = self.task_repository.get_by_date(day.local_date, connection)
        return snapshots, {t.id: t for t in tasks}

    def enqueue_reminder_for_event(
        self,
        day: AutomationDay,
        event: AutomationEvent,
        *,
        now_utc: datetime,
        connection: Connection,
    ) -> tuple[MailOutboxItem | None, str | None]:
        """Prepare and enqueue a reminder outbox row, or return (None, skip_reason_code)."""
        if day.frozen_at is not None:
            return None, "DAY_FROZEN"
        if now_utc >= day.cutoff_utc:
            return None, "CUTOFF_EXCEEDED"
        if not event.task_id:
            return None, "INVALID_INPUT"

        snapshots, task_map = self._load_snapshot_and_tasks(day, connection)
        target_snap = next((s for s in snapshots if s.task_id == event.task_id), None)
        if target_snap is None:
            return None, "TASK_NOT_FOUND"

        if now_utc >= target_snap.start_time_utc:
            return None, "STALE_REMINDER_AFTER_START"

        mins_until = max(
            1,
            math.ceil((target_snap.start_time_utc - now_utc).total_seconds() / 60.0),
        )
        safe_name = _safe_prose_text(target_snap.task_name)
        start_str = format_time_12h(target_snap.start_time_local)
        end_str = format_time_12h(target_snap.end_time_local)

        subject = (
            f"Upcoming Task in {mins_until}m: {safe_name} ({start_str}) "
            f"[{day.correlation_marker}]"
        )

        lines: list[str] = [
            f"Reminder for {day.local_date.isoformat()} ({day.timezone}):",
            "",
            f"Your scheduled task '{safe_name}' starts in {mins_until} minute(s).",
            f"Scheduled window: {start_str} - {end_str} ({target_snap.duration_minutes} minutes)",
            "",
        ]

        if target_snap.task_order > 0:
            prior_snaps = [s for s in snapshots if s.task_order < target_snap.task_order]
            ended_unconfirmed: list[AutomationTaskSnapshot] = []
            still_in_window: list[AutomationTaskSnapshot] = []

            for prev in prior_snaps:
                prev_task = task_map.get(prev.task_id)
                prev_status = prev_task.status if prev_task else TaskStatus.PENDING
                if prev.end_time_utc <= now_utc:
                    if prev_status not in TERMINAL_FEEDBACK_STATUSES:
                        ended_unconfirmed.append(prev)
                elif prev.start_time_utc <= now_utc < prev.end_time_utc:
                    if prev_status not in TERMINAL_FEEDBACK_STATUSES:
                        still_in_window.append(prev)

            lines.append("Today's progress so far:")
            for snap in snapshots:
                t_obj = task_map.get(snap.task_id)
                label = _status_label(snap, t_obj, now_utc, day.timezone)
                lines.append(
                    f"- {_safe_prose_text(snap.task_name)} "
                    f"({format_time_12h(snap.start_time_local)} - {format_time_12h(snap.end_time_local)}): {label}"
                )
            lines.append("")

            if ended_unconfirmed:
                lines.append("Awaiting feedback on ended earlier tasks:")
                for item in ended_unconfirmed:
                    lines.append(
                        f"- {_safe_prose_text(item.task_name)} "
                        f"(ended at {format_time_12h(item.end_time_local)})"
                    )
                lines.append(
                    "Please share whether those ended tasks were completed, partially completed, or incomplete."
                )
                lines.append("")

            if still_in_window:
                lines.append("Currently in scheduled window (not yet ended):")
                for item in still_in_window:
                    lines.append(
                        f"- {_safe_prose_text(item.task_name)} is still in its scheduled window "
                        f"until {format_time_12h(item.end_time_local)} (optional early feedback welcome)."
                    )
                lines.append("")

        lines.extend(
            [
                _level_disclosure(day.feature_level),
                "",
                f"Reference: {day.correlation_marker}",
            ]
        )

        body_text = sanitize_body_text("\n".join(lines))
        outbox_item = MailOutboxItem(
            message_key=event.event_key,
            schedule_id=day.schedule_id,
            local_date=day.local_date,
            event_id=event.id,
            mail_kind=MailKind.REMINDER,
            transport_mode=day.transport_mode,
            sender_account=day.sender_account,
            recipient_email=day.recipient_email,
            subject=subject[:280],
            body_text=body_text,
            rfc_message_id=build_rfc_message_id(event.event_key, day.sender_account),
            correlation_marker=day.correlation_marker,
            task_id=target_snap.task_id,
            not_after_utc=target_snap.start_time_utc,
            created_at_utc=now_utc,
            due_at_utc=event.due_at_utc,
            updated_at_utc=now_utc,
        )
        saved, _ = self.mail_repository.enqueue_idempotent(outbox_item, connection)
        return saved, None

    def enqueue_final_feedback_request(
        self,
        day: AutomationDay,
        event: AutomationEvent,
        *,
        now_utc: datetime,
        connection: Connection,
    ) -> tuple[MailOutboxItem | None, str | None]:
        """Prepare and enqueue the end-of-schedule final feedback request outbox row."""
        if day.frozen_at is not None:
            return None, "DAY_FROZEN"
        if now_utc >= day.cutoff_utc:
            return None, "CUTOFF_EXCEEDED"

        snapshots, task_map = self._load_snapshot_and_tasks(day, connection)
        if not snapshots:
            return None, "TASK_NOT_FOUND"

        last_snap = snapshots[-1]
        outstanding: list[AutomationTaskSnapshot] = []
        for snap in snapshots:
            t_obj = task_map.get(snap.task_id)
            st = t_obj.status if t_obj else TaskStatus.PENDING
            if st not in TERMINAL_FEEDBACK_STATUSES:
                outstanding.append(snap)

        subject = (
            f"Final Task Check-In for {day.local_date.isoformat()} "
            f"[{day.correlation_marker}]"
        )
        lines: list[str] = [
            f"Your final scheduled task for {day.local_date.isoformat()} "
            f"({_safe_prose_text(last_snap.task_name)}, ended at "
            f"{_format_local_hhmm_12h(day.last_task_end_utc, day.timezone)}) has concluded.",
            "",
            "Daily task summary:",
        ]
        for snap in snapshots:
            t_obj = task_map.get(snap.task_id)
            label = _status_label(snap, t_obj, now_utc, day.timezone)
            lines.append(
                f"- {_safe_prose_text(snap.task_name)} "
                f"({format_time_12h(snap.start_time_local)} - {format_time_12h(snap.end_time_local)}): {label}"
            )
        lines.append("")

        if outstanding:
            lines.append("Tasks still awaiting feedback:")
            for snap in outstanding:
                lines.append(f"- {_safe_prose_text(snap.task_name)}")
            lines.append(
                "Please share your completion status (completed, partially completed, or incomplete) "
                "for these tasks, or any corrections to earlier feedback."
            )
        else:
            lines.append(
                f"All tasks currently have recorded statuses. You may still share corrections "
                f"before {_format_local_hhmm_12h(day.cutoff_utc, day.timezone)} ({day.timezone})."
            )

        lines.extend(
            [
                "",
                _level_disclosure(day.feature_level),
                "",
                f"Reference: {day.correlation_marker}",
            ]
        )

        body_text = sanitize_body_text("\n".join(lines))
        outbox_item = MailOutboxItem(
            message_key=event.event_key,
            schedule_id=day.schedule_id,
            local_date=day.local_date,
            event_id=event.id,
            mail_kind=MailKind.FINAL_FEEDBACK_REQUEST,
            transport_mode=day.transport_mode,
            sender_account=day.sender_account,
            recipient_email=day.recipient_email,
            subject=subject[:280],
            body_text=body_text,
            rfc_message_id=build_rfc_message_id(event.event_key, day.sender_account),
            correlation_marker=day.correlation_marker,
            task_id=None,
            not_after_utc=day.cutoff_utc,
            created_at_utc=now_utc,
            due_at_utc=event.due_at_utc,
            updated_at_utc=now_utc,
        )
        saved, _ = self.mail_repository.enqueue_idempotent(outbox_item, connection)
        return saved, None
