"""Shared application and worker service factories (no network or scheduler on import)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from config import AutomationSettings
from core.worker_runtime import WorkerRuntime
from database.connection import initialize_database
from integrations.fake_mail import FakeMailTransport
from integrations.gmail_client import GmailClient, MailTransport
from repositories.automation_repository import AutomationRepository
from repositories.feedback_repository import FeedbackRepository
from repositories.mail_repository import MailRepository
from repositories.planning_repository import PlanningRepository
from repositories.receipt_repository import ReceiptRepository
from repositories.report_repository import ReportRepository
from repositories.schedule_repository import ScheduleRepository
from repositories.task_repository import TaskRepository
from services.automation_service import AutomationService
from services.feedback_interpreter import FeedbackInterpreter
from services.feedback_service import FeedbackService
from services.outbox_service import OutboxService
from services.report_narrator import ReportNarrator
from services.report_service import ReportService
from services.schedule_service import ScheduleService
from services.scheduling_engine import SchedulingEngine
from services.task_service import TaskService
from utils.clock import Clock, SystemClock


@dataclass(frozen=True)
class AppServices:
    clock: Clock
    task_repository: TaskRepository
    schedule_repository: ScheduleRepository
    planning_repository: PlanningRepository
    receipt_repository: ReceiptRepository
    automation_repository: AutomationRepository
    mail_repository: MailRepository
    feedback_repository: FeedbackRepository
    report_repository: ReportRepository
    task_service: TaskService
    schedule_service: ScheduleService
    automation_service: AutomationService
    outbox_service: OutboxService
    feedback_service: FeedbackService
    report_service: ReportService
    automation_settings: AutomationSettings


def build_mail_transport(
    settings: AutomationSettings,
    *,
    clock: Clock | None = None,
) -> MailTransport:
    """Create the configured transport without performing network I/O on construction."""
    if settings.mail_transport == "gmail":
        return GmailClient(settings)
    return FakeMailTransport(
        clock=clock or SystemClock(settings.timezone_name),
        configured_account=settings.gmail_account or None,
    )


def create_app_services(
    *,
    clock: Clock | None = None,
    db_path: Path | str | None = None,
    init_db: bool = True,
    automation_settings: AutomationSettings | None = None,
) -> AppServices:
    effective_settings = automation_settings or AutomationSettings.from_env(
        db_path=db_path
    )
    resolved_db = effective_settings.database_path if db_path is None else db_path
    effective_clock = clock or SystemClock(effective_settings.timezone_name)
    if init_db:
        initialize_database(db_path=resolved_db, clock=effective_clock)

    task_repo = TaskRepository(db_path=resolved_db)
    sched_repo = ScheduleRepository(db_path=resolved_db)
    plan_repo = PlanningRepository(db_path=resolved_db)
    receipt_repo = ReceiptRepository(db_path=resolved_db)
    auto_repo = AutomationRepository(db_path=resolved_db)
    mail_repo = MailRepository(db_path=resolved_db)
    feedback_repo = FeedbackRepository(db_path=resolved_db)
    report_repo = ReportRepository(db_path=resolved_db)
    engine = SchedulingEngine()

    automation_service = AutomationService(
        automation_repository=auto_repo,
        mail_repository=mail_repo,
        schedule_repository=sched_repo,
        receipt_repository=receipt_repo,
        feedback_repository=feedback_repo,
        report_repository=report_repo,
        settings=automation_settings,
        clock=effective_clock,
        db_path=resolved_db,
    )
    outbox_service = OutboxService(
        mail_repository=mail_repo,
        automation_repository=auto_repo,
        receipt_repository=receipt_repo,
        settings=automation_settings,
        clock=effective_clock,
        db_path=resolved_db,
    )
    report_service = ReportService(
        automation_repository=auto_repo,
        report_repository=report_repo,
        task_repository=task_repo,
        schedule_repository=sched_repo,
        mail_repository=mail_repo,
        narrator=ReportNarrator(enabled=effective_settings.report_llm_enabled),
        settings=automation_settings,
        clock=effective_clock,
        db_path=resolved_db,
    )
    feedback_service = FeedbackService(
        automation_repository=auto_repo,
        feedback_repository=feedback_repo,
        task_repository=task_repo,
        interpreter=FeedbackInterpreter(),
        settings=automation_settings,
        clock=effective_clock,
        db_path=resolved_db,
        report_service=report_service,
    )
    task_service = TaskService(
        repository=task_repo,
        schedule_repository=sched_repo,
        planning_repository=plan_repo,
        receipt_repository=receipt_repo,
        engine=engine,
        clock=effective_clock,
        db_path=resolved_db,
    )
    schedule_service = ScheduleService(
        repository=sched_repo,
        engine=engine,
        task_repository=task_repo,
        planning_repository=plan_repo,
        receipt_repository=receipt_repo,
        automation_repository=auto_repo,
        automation_service=automation_service,
        clock=effective_clock,
        db_path=resolved_db,
    )

    return AppServices(
        clock=effective_clock,
        task_repository=task_repo,
        schedule_repository=sched_repo,
        planning_repository=plan_repo,
        receipt_repository=receipt_repo,
        automation_repository=auto_repo,
        mail_repository=mail_repo,
        feedback_repository=feedback_repo,
        report_repository=report_repo,
        task_service=task_service,
        schedule_service=schedule_service,
        automation_service=automation_service,
        outbox_service=outbox_service,
        feedback_service=feedback_service,
        report_service=report_service,
        automation_settings=effective_settings,
    )


def create_worker_runtime(
    *,
    clock: Clock | None = None,
    db_path: Path | str | None = None,
    init_db: bool = True,
    settings: AutomationSettings | None = None,
    mail_transport: MailTransport | None = None,
    feedback_model: object | None = None,
    report_model: object | None = None,
    owner_id: str | None = None,
) -> WorkerRuntime:
    effective_settings = settings or AutomationSettings.from_env(db_path=db_path)
    resolved_db = effective_settings.database_path if db_path is None else db_path
    effective_clock = clock or SystemClock(effective_settings.timezone_name)
    if init_db:
        initialize_database(db_path=resolved_db, clock=effective_clock)

    transport = mail_transport or build_mail_transport(
        effective_settings, clock=effective_clock
    )
    return WorkerRuntime(
        settings=effective_settings,
        clock=effective_clock,
        mail_transport=transport,
        feedback_model=feedback_model,
        report_model=report_model,
        owner_id=owner_id,
    )
