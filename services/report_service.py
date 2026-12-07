"""Phase 6 daily report lifecycle, versioning, Markdown rendering, and outbox orchestration."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from typing import Any
from uuid import uuid4

from config import AutomationSettings
from core.logging_utils import get_logger, log_event
from database.connection import read_connection, write_connection
from integrations.gmail_client import build_rfc_message_id
from models.automation import (
    AutomationDay,
    AutomationTaskSnapshot,
    MailKind,
    MailOutboxItem,
    OutboxState,
    TransportMode,
)
from models.report import (
    DailyReport,
    DailyReportMetrics,
    ReportGenerationReason,
    ReportState,
    ReportVersion,
)
from models.task import TaskStatus
from repositories.automation_repository import AutomationRepository
from repositories.mail_repository import MailRepository
from repositories.report_repository import ReportRepository
from repositories.schedule_repository import ScheduleRepository
from repositories.task_repository import TaskRepository
from services.report_metrics import compute_daily_metrics, compute_meaningful_digest
from services.report_narrator import (
    NarrativeResult,
    ReportNarrator,
    build_deterministic_narrative,
)
from utils.clock import Clock, SystemClock

_LOGGER = get_logger("productivity_agent.report")
_CONFIRMED_FEEDBACK_STATUSES = frozenset(
    {
        TaskStatus.COMPLETED.value,
        TaskStatus.PARTIALLY_COMPLETED.value,
        TaskStatus.INCOMPLETE.value,
    }
)
INITIAL_REPORT_FALLBACK_GRACE_MINUTES = 15


def render_report_markdown(version: ReportVersion, *, state: ReportState | None = None) -> str:
    """Render deterministic Markdown document suitable for download or display."""
    m = version.metrics
    status_badge = "FINAL" if version.is_final_version or state == ReportState.FINALIZED else "GENERATED (PRE-CUTOFF)"
    lines = [
        f"# Daily Productivity Report — {version.local_date.isoformat()}",
        "",
        f"- **Version:** v{version.version} ({status_badge})",
        f"- **Generation Reason:** `{version.generation_reason.value}`",
        f"- **Narrative Source:** `{version.narrative_source}`",
        f"- **Schedule Window ({m.timezone}):** {m.window_start_local} – {m.window_end_local} ({m.window_minutes} min total, {m.free_minutes} min unscheduled)",
        f"- **Generated At (UTC):** {version.created_at_utc.isoformat()}",
        "",
        "## Summary Metrics",
        "",
        f"- **Planned Tasks:** {m.planned_count} ({m.planned_minutes} planned minutes)",
        f"- **Completed:** {m.completed_count} ({m.completed_planned_minutes} **planned minutes completed** — based on planned block duration, not tracked focus time)",
        f"- **Partially Completed:** {m.partially_completed_count} ({m.partially_completed_planned_minutes} planned minutes; not counted as completed)",
        f"- **Incomplete:** {m.incomplete_count} ({m.incomplete_planned_minutes} planned minutes)",
        f"- **Unconfirmed:** {m.unconfirmed_count} ({m.unconfirmed_planned_minutes} planned minutes — pending: {m.pending_count}, in window: {m.in_window_count}, awaiting feedback: {m.awaiting_feedback_count})",
        f"- **Completion Rate:** {m.completion_rate_pct}",
        f"- **Confirmed Feedback Coverage:** {m.confirmed_feedback_coverage_pct} ({m.confirmed_feedback_count}/{m.planned_count})",
        f"- **Remaining Not Fully Completed:** {m.remaining_not_fully_completed_count}",
        "",
        "## Narrative Summary",
        "",
        version.narrative_summary,
        "",
        "## Next-Day Suggestions",
        "",
    ]
    if version.suggestions:
        for item in version.suggestions:
            lines.append(f"- {item}")
    else:
        lines.append("- None")

    lines.extend(["", "## Task Breakdown", ""])
    if not m.task_entries:
        lines.append("_No planned tasks recorded for this day._")
    else:
        lines.extend(
            [
                "| # | Task | Window | Planned Min | Status | Feedback Note |",
                "|---|------|--------|-------------|--------|---------------|",
            ]
        )
        for entry in m.task_entries:
            note = (entry.feedback_note or "").replace("|", "\\|")
            name = entry.task_name.replace("|", "\\|")
            lines.append(
                f"| {entry.task_order + 1} | {name} | {entry.start_time_local}-{entry.end_time_local} | "
                f"{entry.duration_minutes} | {entry.status} | {note or '-'} |"
            )

    lines.extend(
        [
            "",
            f"_Meaningful Digest: `{version.meaningful_digest[:16]}...`_",
        ]
    )
    return "\n".join(lines)


def render_report_email_body(
    day: AutomationDay,
    version: ReportVersion,
) -> str:
    """Render grounded plain-text + Markdown report email body with correlation marker."""
    m = version.metrics
    phase_label = "FINAL DAILY REPORT" if version.is_final_version else "DAILY REPORT UPDATE"
    lines = [
        f"[{day.correlation_marker}] {phase_label} — {day.local_date.isoformat()} (Version {version.version})",
        "",
        f"Completion Rate: {m.completion_rate_pct} ({m.completed_count}/{m.planned_count} completed)",
        f"Planned Minutes Completed: {m.completed_planned_minutes} min of {m.planned_minutes} planned min (planned block duration only)",
        f"Partially Completed: {m.partially_completed_count} | Incomplete: {m.incomplete_count} | Unconfirmed: {m.unconfirmed_count}",
        f"Confirmed Feedback Coverage: {m.confirmed_feedback_coverage_pct}",
        "",
        "Summary:",
        version.narrative_summary,
        "",
        "Tasks:",
    ]
    if not m.task_entries:
        lines.append("- (No scheduled tasks)")
    else:
        for entry in m.task_entries:
            note_part = f" — Note: {entry.feedback_note}" if entry.feedback_note else ""
            lines.append(
                f"- [{entry.start_time_local}-{entry.end_time_local}] {entry.task_name} "
                f"({entry.duration_minutes}m): {entry.status}{note_part}"
            )
    if version.suggestions:
        lines.extend(["", "Next-Day Suggestions:"])
        for item in version.suggestions:
            lines.append(f"- {item}")

    if not version.is_final_version:
        lines.extend(
            [
                "",
                "Note: Pre-cutoff preliminary report. Reply to a reminder/feedback email before 23:59 local time if any task status needs an update.",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "Note: Finalized at day cutoff. No further revisions will be generated for this date.",
            ]
        )
    return "\n".join(lines)


class ReportService:
    """Deterministic metrics, grounded narrative, immutable report versioning & delivery."""

    def __init__(
        self,
        *,
        automation_repository: AutomationRepository,
        report_repository: ReportRepository,
        task_repository: TaskRepository,
        schedule_repository: ScheduleRepository,
        mail_repository: MailRepository,
        narrator: ReportNarrator | None = None,
        settings: AutomationSettings | None = None,
        clock: Clock | None = None,
        db_path: Path | str | None = None,
    ):
        self.db_path = db_path or automation_repository.db_path
        self.automation_repository = automation_repository
        self.report_repository = report_repository
        self.task_repository = task_repository
        self.schedule_repository = schedule_repository
        self.mail_repository = mail_repository
        self.clock = clock or SystemClock()
        self._explicit_settings = settings
        self.narrator = narrator

    def get_settings(self) -> AutomationSettings:
        if self._explicit_settings is not None:
            return self._explicit_settings
        return AutomationSettings.from_env(db_path=self.db_path)

    def effective_report_llm_enabled(self) -> bool:
        settings = self.get_settings()
        db_consent = self.report_repository.get_report_llm_consent()
        if db_consent is not None:
            return db_consent
        return settings.report_llm_enabled

    def compute_day_metrics_and_digest(
        self,
        day: AutomationDay,
        connection: Connection,
    ) -> tuple[DailyReportMetrics, str, list[AutomationTaskSnapshot]]:
        snapshots = self.automation_repository.get_tasks_for_schedule(
            day.schedule_id, connection
        )
        schedule = self.schedule_repository.get_by_date(day.local_date, connection)
        tasks = self.task_repository.get_by_date(day.local_date, connection)
        tasks_by_id = {t.id: t for t in tasks}
        metrics = compute_daily_metrics(
            day=day,
            schedule=schedule,
            task_snapshots=snapshots,
            tasks_by_id=tasks_by_id,
        )
        digest = compute_meaningful_digest(metrics)
        return metrics, digest, snapshots

    def prepare_narrative_outside_lock(
        self,
        metrics: DailyReportMetrics,
        *,
        use_llm: bool | None = None,
    ) -> tuple[str, NarrativeResult]:
        """Prepare narrative outside any SQLite transaction; keyed by digest to prevent stale use."""
        effective_llm = (
            self.effective_report_llm_enabled() if use_llm is None else use_llm
        )
        if effective_llm and self.narrator is not None:
            res = self.narrator.generate(metrics, use_llm=True)
        else:
            res = NarrativeResult(
                output=build_deterministic_narrative(metrics),
                narrative_source="deterministic",
            )
        return compute_meaningful_digest(metrics), res

    def _enqueue_report_outbox_in_txn(
        self,
        *,
        day: AutomationDay,
        version: ReportVersion,
        now_utc: datetime,
        connection: Connection,
    ) -> MailOutboxItem:
        message_key = f"{day.schedule_id}:DAILY_REPORT:v{version.version}"
        final_suffix = " - Final" if version.is_final_version else ""
        subject = (
            f"[{day.correlation_marker}] Daily Productivity Report "
            f"(v{version.version}{final_suffix}) — {day.local_date.isoformat()}"
        )
        item = MailOutboxItem(
            message_key=message_key,
            schedule_id=day.schedule_id,
            local_date=day.local_date,
            event_id=None,
            mail_kind=MailKind.DAILY_REPORT,
            transport_mode=day.transport_mode,
            sender_account=day.sender_account,
            recipient_email=day.recipient_email,
            subject=subject,
            body_text=render_report_email_body(day, version),
            rfc_message_id=build_rfc_message_id(message_key, day.sender_account),
            correlation_marker=day.correlation_marker,
            task_id=None,
            report_version=version.version,
            not_after_utc=None,
            created_at_utc=now_utc,
            due_at_utc=now_utc,
            state=OutboxState.QUEUED,
            updated_at_utc=now_utc,
        )
        saved, _ = self.mail_repository.enqueue_idempotent(item, connection)
        return saved

    def _create_and_enqueue_version_in_txn(
        self,
        *,
        day: AutomationDay,
        existing_report: DailyReport | None,
        metrics: DailyReportMetrics,
        digest: str,
        reason: ReportGenerationReason,
        is_final: bool,
        now_utc: datetime,
        connection: Connection,
        trigger_inbound_id: str | None = None,
        feedback_event_ids: list[str] | None = None,
        prepared_narrative: tuple[str, NarrativeResult] | None = None,
    ) -> tuple[DailyReport, ReportVersion]:
        next_version_num = (
            1 if existing_report is None else existing_report.current_version + 1
        )
        if prepared_narrative is not None and prepared_narrative[0] == digest:
            nar_res = prepared_narrative[1]
        else:
            nar_res = NarrativeResult(
                output=build_deterministic_narrative(metrics),
                narrative_source="deterministic",
            )

        report_obj = DailyReport(
            schedule_id=day.schedule_id,
            local_date=day.local_date,
            state=ReportState.FINALIZED if is_final else ReportState.GENERATED,
            current_version=next_version_num,
            latest_meaningful_digest=digest,
            cutoff_utc=day.cutoff_utc,
            finalized_at_utc=now_utc if is_final else None,
            created_at_utc=(
                existing_report.created_at_utc if existing_report else now_utc
            ),
            updated_at_utc=now_utc,
        )
        version_obj = ReportVersion(
            id=str(uuid4()),
            schedule_id=day.schedule_id,
            local_date=day.local_date,
            version=next_version_num,
            is_final_version=is_final,
            generation_reason=reason,
            meaningful_digest=digest,
            metrics=metrics,
            narrative_summary=nar_res.output.summary,
            suggestions=list(nar_res.output.next_day_suggestions),
            narrative_source=nar_res.narrative_source,
            trigger_inbound_id=trigger_inbound_id,
            feedback_event_ids=list(feedback_event_ids or []),
            created_at_utc=now_utc,
        )
        saved_report, saved_version = self.report_repository.append_version_in_txn(
            report_obj, version_obj, connection
        )
        self._enqueue_report_outbox_in_txn(
            day=day, version=saved_version, now_utc=now_utc, connection=connection
        )
        log_event(
            _LOGGER,
            "daily_report_version_created",
            schedule_id=day.schedule_id[:8],
            local_date=day.local_date.isoformat(),
            version=saved_version.version,
            reason=reason.value,
            final=is_final,
            narrative_source=saved_version.narrative_source,
        )
        return saved_report, saved_version

    def _is_initial_generation_eligible(
        self,
        day: AutomationDay,
        *,
        snapshots: list[AutomationTaskSnapshot],
        metrics: DailyReportMetrics,
        now_utc: datetime,
        connection: Connection,
    ) -> ReportGenerationReason | None:
        """Check §6.1 earliest automatic trigger rules before cutoff."""
        if day.feature_level < 6:
            return None
        if day.frozen_at is not None or now_utc >= day.cutoff_utc:
            return None
        if now_utc < day.last_task_end_utc:
            return None

        # Check if last task has confirmed feedback
        if snapshots:
            last_snap = max(snapshots, key=lambda s: (s.end_time_utc, s.task_order))
            last_entry = next(
                (e for e in metrics.task_entries if e.task_id == last_snap.task_id), None
            )
            if (
                last_entry is not None
                and last_entry.status in _CONFIRMED_FEEDBACK_STATUSES
            ):
                return ReportGenerationReason.LAST_TASK_FEEDBACK_ARRIVED

        # Check if any confirmed feedback event was applied at/after last_task_end_utc
        row = connection.execute(
            """
            SELECT 1 FROM feedback_events
            WHERE schedule_id = ?
              AND event_disposition = 'applied'
              AND applied_at_utc >= ?
            LIMIT 1
            """,
            (day.schedule_id, day.last_task_end_utc.isoformat()),
        ).fetchone()
        if row is not None:
            return ReportGenerationReason.LAST_TASK_FEEDBACK_ARRIVED

        # Check fallback grace window after last_task_end_utc
        grace_deadline = day.last_task_end_utc + timedelta(
            minutes=INITIAL_REPORT_FALLBACK_GRACE_MINUTES
        )
        if now_utc >= grace_deadline:
            return ReportGenerationReason.LAST_TASK_END_READY

        return None

    def try_generate_initial_after_last_end_in_txn(
        self,
        day: AutomationDay,
        *,
        now_utc: datetime,
        connection: Connection,
        prepared_narrative: tuple[str, NarrativeResult] | None = None,
    ) -> ReportVersion | None:
        """Generate initial pre-cutoff report v1 if eligible and not yet generated."""
        if day.feature_level < 6:
            return None
        existing = self.report_repository.get_daily_report(
            day.schedule_id, connection=connection
        )
        if existing is not None:
            return None

        metrics, digest, snapshots = self.compute_day_metrics_and_digest(
            day, connection
        )
        reason = self._is_initial_generation_eligible(
            day,
            snapshots=snapshots,
            metrics=metrics,
            now_utc=now_utc,
            connection=connection,
        )
        if reason is None:
            return None

        _, version = self._create_and_enqueue_version_in_txn(
            day=day,
            existing_report=None,
            metrics=metrics,
            digest=digest,
            reason=reason,
            is_final=False,
            now_utc=now_utc,
            connection=connection,
            prepared_narrative=prepared_narrative,
        )
        return version

    def on_feedback_committed_in_txn(
        self,
        day: AutomationDay,
        *,
        now_utc: datetime,
        trigger_inbound_id: str,
        feedback_event_ids: list[str],
        connection: Connection,
        prepared_narrative: tuple[str, NarrativeResult] | None = None,
    ) -> ReportVersion | None:
        """Generate v1 (after last task end) or vN+1 revision if meaningful digest changed."""
        if day.feature_level < 6:
            return None
        if day.frozen_at is not None or now_utc >= day.cutoff_utc:
            return None
        if now_utc < day.last_task_end_utc:
            return None

        existing = self.report_repository.get_daily_report(
            day.schedule_id, connection=connection
        )
        if existing is not None and existing.state == ReportState.FINALIZED:
            return None

        metrics, digest, _ = self.compute_day_metrics_and_digest(day, connection)
        if existing is None:
            _, version = self._create_and_enqueue_version_in_txn(
                day=day,
                existing_report=None,
                metrics=metrics,
                digest=digest,
                reason=ReportGenerationReason.LAST_TASK_FEEDBACK_ARRIVED,
                is_final=False,
                now_utc=now_utc,
                connection=connection,
                trigger_inbound_id=trigger_inbound_id,
                feedback_event_ids=feedback_event_ids,
                prepared_narrative=prepared_narrative,
            )
            return version

        if existing.latest_meaningful_digest == digest:
            return None

        _, version = self._create_and_enqueue_version_in_txn(
            day=day,
            existing_report=existing,
            metrics=metrics,
            digest=digest,
            reason=ReportGenerationReason.FEEDBACK_REVISION,
            is_final=False,
            now_utc=now_utc,
            connection=connection,
            trigger_inbound_id=trigger_inbound_id,
            feedback_event_ids=feedback_event_ids,
            prepared_narrative=prepared_narrative,
        )
        return version

    def finalize_at_cutoff_in_txn(
        self,
        day: AutomationDay,
        *,
        now_utc: datetime,
        connection: Connection,
        is_recovery: bool = False,
        prepared_narrative: tuple[str, NarrativeResult] | None = None,
    ) -> tuple[DailyReport, ReportVersion | None]:
        """Finalize day report at cutoff (or recovery), avoiding duplicate unchanged versions."""
        existing = self.report_repository.get_daily_report(
            day.schedule_id, connection=connection
        )
        if existing is not None and existing.state == ReportState.FINALIZED:
            return existing, None

        metrics, digest, _ = self.compute_day_metrics_and_digest(day, connection)
        reason = (
            ReportGenerationReason.RECOVERY_FINALIZATION
            if is_recovery
            else ReportGenerationReason.CUTOFF_FINALIZATION
        )

        if existing is None or existing.latest_meaningful_digest != digest:
            saved_report, saved_version = self._create_and_enqueue_version_in_txn(
                day=day,
                existing_report=existing,
                metrics=metrics,
                digest=digest,
                reason=reason,
                is_final=True,
                now_utc=now_utc,
                connection=connection,
                prepared_narrative=prepared_narrative,
            )
            return saved_report, saved_version

        finalized = self.report_repository.finalize_existing_without_new_version_in_txn(
            day.schedule_id,
            finalized_at_utc=now_utc,
            updated_at_utc=now_utc,
            connection=connection,
        )
        log_event(
            _LOGGER,
            "daily_report_finalized_unchanged",
            schedule_id=day.schedule_id[:8],
            local_date=day.local_date.isoformat(),
            version=finalized.current_version,
        )
        return finalized, None

    def run_pending_report_generation(
        self,
        *,
        owner_id: str,
        fencing_token: int,
    ) -> int:
        """Worker phase: generate initial v1 reports after last_task_end and recover frozen days."""
        generated_count = 0
        now_utc = self.clock.now_utc()

        # 1. Inspect unfrozen level-6+ days eligible for pre-cutoff initial v1
        with read_connection(self.db_path) as conn:
            unfrozen = [
                d
                for d in self.automation_repository.list_unfrozen_days(conn)
                if d.feature_level >= 6
            ]
            recovery_sched_ids = self.report_repository.list_frozen_days_needing_finalization(
                min_feature_level=6, connection=conn
            )

        for candidate_day in unfrozen:
            if candidate_day.frozen_at is not None or now_utc >= candidate_day.cutoff_utc:
                continue
            with read_connection(self.db_path) as conn:
                if (
                    self.report_repository.get_daily_report(
                        candidate_day.schedule_id, connection=conn
                    )
                    is not None
                ):
                    continue
                metrics, digest, snapshots = self.compute_day_metrics_and_digest(
                    candidate_day, conn
                )
                eligible_reason = self._is_initial_generation_eligible(
                    candidate_day,
                    snapshots=snapshots,
                    metrics=metrics,
                    now_utc=now_utc,
                    connection=conn,
                )
                if eligible_reason is None:
                    continue

            prepared = self.prepare_narrative_outside_lock(metrics)
            commit_now = self.clock.now_utc()
            with write_connection(self.db_path) as conn:
                self.automation_repository.verify_lease(
                    owner_id, fencing_token, commit_now, conn
                )
                fresh_day = self.automation_repository.get_day_by_schedule_id(
                    candidate_day.schedule_id, conn
                )
                if fresh_day is None:
                    continue
                created = self.try_generate_initial_after_last_end_in_txn(
                    fresh_day,
                    now_utc=commit_now,
                    connection=conn,
                    prepared_narrative=prepared,
                )
                if created is not None:
                    generated_count += 1

        # 2. Recover any frozen feature_level >= 6 day lacking a finalized report
        for sched_id in recovery_sched_ids:
            with read_connection(self.db_path) as conn:
                day_row = self.automation_repository.get_day_by_schedule_id(sched_id, conn)
                if day_row is None or day_row.feature_level < 6:
                    continue
                metrics, _, _ = self.compute_day_metrics_and_digest(day_row, conn)

            prepared = self.prepare_narrative_outside_lock(metrics)
            commit_now = self.clock.now_utc()
            with write_connection(self.db_path) as conn:
                self.automation_repository.verify_lease(
                    owner_id, fencing_token, commit_now, conn
                )
                fresh_day = self.automation_repository.get_day_by_schedule_id(
                    sched_id, conn
                )
                if fresh_day is None:
                    continue
                _, created = self.finalize_at_cutoff_in_txn(
                    fresh_day,
                    now_utc=commit_now,
                    connection=conn,
                    is_recovery=True,
                    prepared_narrative=prepared,
                )
                if created is not None:
                    generated_count += 1

        return generated_count

    def get_live_statistics(
        self,
        target_date: date | None = None,
    ) -> DailyReportMetrics:
        """Compute strictly deterministic live statistics for a date (safe with 0 tasks/unconfirmed)."""
        day_date = target_date or self.clock.today()
        settings = self.get_settings()
        with read_connection(self.db_path) as conn:
            day = self.automation_repository.get_day_by_date(day_date, conn)
            if day is not None:
                metrics, _, _ = self.compute_day_metrics_and_digest(day, conn)
                return metrics

            schedule = self.schedule_repository.get_by_date(day_date, conn)
            tasks = self.task_repository.get_by_date(day_date, conn)
            tasks_by_id = {t.id: t for t in tasks}
            if schedule is not None:
                pseudo_snaps = [
                    AutomationTaskSnapshot(
                        id=f"live-{idx}-{item.task_id}",
                        schedule_id=schedule.id,
                        task_id=item.task_id,
                        task_order=idx,
                        task_name=item.task_name,
                        duration_minutes=item.duration_minutes,
                        start_time_local=item.start_time,
                        end_time_local=item.end_time,
                        start_time_utc=self.clock.now_utc(),
                        end_time_utc=self.clock.now_utc(),
                        is_preferred=item.is_preferred,
                    )
                    for idx, item in enumerate(schedule.tasks)
                ]
                pseudo_day = AutomationDay(
                    schedule_id=schedule.id,
                    local_date=day_date,
                    timezone=settings.timezone_name,
                    activated_at=self.clock.now_utc(),
                    cutoff_utc=self.clock.now_utc(),
                    last_task_end_utc=self.clock.now_utc(),
                    transport_mode=TransportMode(settings.mail_transport),
                    sender_account=settings.gmail_account or "local@local.test",
                    recipient_email=settings.recipient_email or "user@local.test",
                    feature_level=settings.feature_level,
                    correlation_marker=f"LIVE-{day_date.strftime('%Y%m%d')}",
                )
                return compute_daily_metrics(
                    day=pseudo_day,
                    schedule=schedule,
                    task_snapshots=pseudo_snaps,
                    tasks_by_id=tasks_by_id,
                )

            pseudo_day = AutomationDay(
                schedule_id=f"unscheduled-{day_date.isoformat()}",
                local_date=day_date,
                timezone=settings.timezone_name,
                activated_at=self.clock.now_utc(),
                cutoff_utc=self.clock.now_utc(),
                last_task_end_utc=self.clock.now_utc(),
                transport_mode=TransportMode(settings.mail_transport),
                sender_account=settings.gmail_account or "local@local.test",
                recipient_email=settings.recipient_email or "user@local.test",
                feature_level=settings.feature_level,
                correlation_marker=f"LIVE-{day_date.strftime('%Y%m%d')}",
            )
            return compute_daily_metrics(
                day=pseudo_day,
                schedule=None,
                task_snapshots=[],
                tasks_by_id=tasks_by_id,
            )

    def get_report_overview(
        self,
        target_date: date | None = None,
        *,
        version: int | None = None,
    ) -> dict[str, Any]:
        """Read-only summary for UI, CLI, and read-only planning tools."""
        day_date = target_date or self.clock.today()
        live_metrics = self.get_live_statistics(day_date)
        with read_connection(self.db_path) as conn:
            report = self.report_repository.get_daily_report_by_date(day_date, conn)
            versions = (
                self.report_repository.list_versions(report.schedule_id, conn)
                if report is not None
                else []
            )
            db_consent = self.report_repository.get_report_llm_consent(conn)

        selected_version: ReportVersion | None = None
        if versions:
            if version is not None and version > 0:
                selected_version = next(
                    (v for v in versions if v.version == version), None
                )
            else:
                selected_version = versions[-1]

        settings = self.get_settings()
        effective_llm = (
            db_consent if db_consent is not None else settings.report_llm_enabled
        )
        return {
            "date": day_date,
            "state": report.state if report is not None else ReportState.NOT_GENERATED,
            "report": report,
            "versions": versions,
            "latest_version": versions[-1] if versions else None,
            "selected_version": selected_version,
            "live_metrics": live_metrics,
            "report_llm_consent_db": db_consent,
            "report_llm_enabled_effective": effective_llm,
            "markdown": (
                render_report_markdown(
                    selected_version,
                    state=report.state if report is not None else None,
                )
                if selected_version is not None
                else None
            ),
        }
