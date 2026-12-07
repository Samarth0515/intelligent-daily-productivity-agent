"""CLI entrypoint for the Intelligent Daily Productivity Agent with reviewed-ID approval."""

from __future__ import annotations

from uuid import uuid4

from agent import ProductivityAgent
from core.errors import AppError
from core.factory import AppServices, create_app_services
from models.schedule import ScheduleStatus
from utils.time_parser import format_time_12h


def _print_tasks(services: AppServices) -> None:
    tasks = services.task_service.get_tasks()
    if not tasks:
        print("No tasks saved for today.")
        return
    total_min = sum(t.duration_minutes for t in tasks)
    print(f"\nToday's Tasks ({len(tasks)} total, {total_min} min):")
    for idx, task in enumerate(tasks, start=1):
        pref = (
            f" | preferred {format_time_12h(task.preferred_start_time)}"
            if task.preferred_start_time
            else " | flexible"
        )
        print(f"  {idx}. {task.name} ({task.duration_minutes} min{pref}) [{task.status.value}]")


def _print_schedule(services: AppServices) -> None:
    schedule = services.schedule_service.get_schedule()
    if schedule is None:
        window = services.schedule_service.get_planning_window()
        if window and window.start_time and window.end_time:
            print(
                f"\nNo schedule exists yet. Saved window: "
                f"{format_time_12h(window.start_time)} - {format_time_12h(window.end_time)}"
            )
        else:
            print("\nNo schedule exists for today.")
        return

    print(
        f"\nSchedule [{schedule.status.value.upper()}] ID={schedule.id} "
        f"({format_time_12h(schedule.start_time)} - {format_time_12h(schedule.end_time)}, "
        f"free {schedule.free_minutes} min):"
    )
    if schedule.legacy_unverified:
        print("  WARNING: Legacy unverified draft — regenerate before confirming.")
    for item in schedule.tasks:
        tag = "preferred" if item.is_preferred else "auto"
        print(
            f"  {format_time_12h(item.start_time)} - {format_time_12h(item.end_time)} : "
            f"{item.task_name} ({item.duration_minutes} min, {tag})"
        )


def handle_confirm_command(services: AppServices, arg: str = "") -> str:
    schedule = services.schedule_service.get_schedule()
    if schedule is None:
        return "No draft schedule exists for today."

    tokens = arg.strip().split()
    enroll_flag: bool | None = None
    id_tokens: list[str] = []
    for tok in tokens:
        if tok == "--enroll":
            enroll_flag = True
        elif tok == "--no-enroll":
            enroll_flag = False
        else:
            id_tokens.append(tok)

    target_id = " ".join(id_tokens).strip()
    if not target_id:
        _print_schedule(services)
        if schedule.status != ScheduleStatus.DRAFT:
            return f"Schedule {schedule.id} is already {schedule.status.value}."
        if schedule.legacy_unverified:
            return "Cannot confirm legacy unverified draft. Regenerate it first."
        auto_note = (
            " and enroll in reminder automation"
            if (
                enroll_flag is True
                or (
                    enroll_flag is None
                    and services.automation_service.should_auto_enroll_on_confirm()
                )
            )
            else ""
        )
        answer = (
            input(f"Confirm reviewed schedule {schedule.id}{auto_note}? [y/N]: ")
            .strip()
            .lower()
        )
        if answer not in {"y", "yes"}:
            return "Confirmation cancelled."
        target_id = schedule.id

    confirmed, already_confirmed = services.schedule_service.confirm_schedule(
        target_id,
        expected_date=schedule.schedule_date,
        enroll_automation=enroll_flag,
    )
    day = services.automation_repository.get_day_by_schedule_id(confirmed.id)
    enroll_suffix = (
        f" Automation active ({day.transport_mode.value}, level {day.feature_level})."
        if day is not None
        else " Automation not enrolled."
    )
    if already_confirmed:
        return f"Schedule {confirmed.id} was already confirmed.{enroll_suffix}"
    return f"Schedule {confirmed.id} confirmed and locked.{enroll_suffix}"


def handle_activate_command(services: AppServices) -> str:
    day, created = services.automation_service.activate_confirmed_today()
    if not created:
        return (
            f"Today's schedule is already enrolled in automation "
            f"({day.transport_mode.value}, level {day.feature_level})."
        )
    return (
        f"Activated reminder automation for {day.local_date.isoformat()} "
        f"({day.transport_mode.value}, level {day.feature_level})."
    )


def _print_automation_status(services: AppServices) -> None:
    overview = services.automation_service.get_today_overview()
    settings = overview["settings"]
    day = overview["day"]
    health = overview["health"]
    outbox = overview["outbox"]
    inbound = overview["inbound_messages"]
    audits = overview["feedback_events"]

    print(
        f"\nAutomation Status: enabled={settings.automation_enabled}, "
        f"transport={settings.mail_transport}, level={settings.feature_level}, "
        f"email_llm_enabled={overview['email_llm_enabled_effective']}"
    )
    print(f"Gmail Auth: [{overview['gmail_auth']['code']}] {overview['gmail_auth']['message']}")
    if day is None:
        print("Today Enrollment: not enrolled")
    else:
        print(
            f"Today Enrollment: {day.enrollment_status.value} "
            f"(transport={day.transport_mode.value}, level={day.feature_level}, "
            f"marker={day.correlation_marker}, frozen_at={day.frozen_at})"
        )
    if health is None:
        print("Worker Health: no ticks recorded yet (run `python -m worker`).")
    else:
        print(
            f"Worker Health: {health.worker_status.value}, ticks={health.ticks_total}, "
            f"sent={health.emails_sent_total}, skipped={health.emails_skipped_total}, "
            f"failed={health.emails_failed_total}"
        )
    if outbox:
        print(f"Outbox ({len(outbox)}):")
        for item in outbox:
            print(
                f"  - {item.mail_kind.value} [{item.state.value}] "
                f"attempts={item.attempts} err={item.last_error_code or '-'}"
            )
    if inbound:
        print(f"Inbound Replies ({len(inbound)}):")
        for item in inbound:
            print(
                f"  - [{item.state.value}] from={item.sender_email} "
                f"code={item.reason_code or '-'} detail={item.reason_detail or '-'}"
            )
    if audits:
        print(f"Feedback Audits ({len(audits)}):")
        for ev in audits:
            print(
                f"  - [{ev.event_disposition.value}] outcome={ev.outcome.value} "
                f"{ev.before_status}->{ev.after_status} note={ev.feedback_note or '-'}"
            )
    for msg in overview["mismatches"]:
        print(f"WARNING: {msg}")


def _print_daily_statistics(services: AppServices) -> None:
    m = services.report_service.get_live_statistics()
    print(f"\nDaily Productivity Statistics ({m.local_date.isoformat()}, {m.timezone}):")
    print(
        f"  Window: {m.window_start_local} - {m.window_end_local} "
        f"({m.window_minutes} min total, {m.free_minutes} min free)"
    )
    print(
        f"  Tasks: {m.planned_count} planned | {m.completed_count} completed | "
        f"{m.partially_completed_count} partially completed | {m.incomplete_count} incomplete | "
        f"{m.unconfirmed_count} unconfirmed (pending={m.pending_count}, "
        f"in_window={m.in_window_count}, awaiting_feedback={m.awaiting_feedback_count})"
    )
    print(
        f"  Completion Rate: {m.completion_rate_pct} | "
        f"Confirmed Feedback Coverage: {m.confirmed_feedback_coverage_pct}"
    )
    print(
        f"  Planned Minutes Completed: {m.completed_planned_minutes} min / {m.planned_minutes} planned min "
        "(planned block duration only; not actual tracked focus time)"
    )


def _print_daily_report(services: AppServices, arg: str = "") -> None:
    requested_version: int | None = None
    cleaned = arg.strip()
    if cleaned:
        if not cleaned.isdigit() or int(cleaned) <= 0:
            print("Usage: report [version_number]")
            return
        requested_version = int(cleaned)

    overview = services.report_service.get_report_overview(version=requested_version)
    state = overview["state"]
    if state.value == "not_generated":
        print(
            f"\nDaily Report ({overview['date'].isoformat()}): not_generated yet "
            "(generated after last task end + confirmed feedback or 15m grace, finalized at 23:59 cutoff)."
        )
        _print_daily_statistics(services)
        return

    sel = overview["selected_version"]
    if sel is None:
        versions = [str(v.version) for v in overview["versions"]]
        print(
            f"\nReport version {requested_version} not found. "
            f"Available versions: {', '.join(versions)}"
        )
        return

    print(
        f"\nDaily Report Status: {state.value.upper()} | "
        f"Showing v{sel.version} of {[v.version for v in overview['versions']]}"
    )
    print(overview["markdown"])


def main() -> None:
    services = create_app_services()
    agent = ProductivityAgent(
        task_service=services.task_service,
        schedule_service=services.schedule_service,
        report_service=services.report_service,
        clock=services.clock,
    )

    print("=" * 64)
    print("Intelligent Daily Productivity Agent (Phase 6 CLI)")
    print(
        "Commands: 'tasks', 'schedule', 'confirm [id]', 'activate', "
        "'automation', 'feedback', 'stats', 'report [v]', 'new', 'retry', 'exit'"
    )
    print("=" * 64)

    last_retryable: dict | None = None

    while True:
        try:
            user_input = input("\nYou: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nAgent: Goodbye!")
            break

        if not user_input:
            continue

        lowered = user_input.lower()
        if lowered in {"exit", "quit"}:
            print("Agent: Goodbye!")
            break
        if lowered == "new":
            agent.reset_conversation()
            last_retryable = None
            print("Agent: Started a new conversation. Stored tasks and schedules were preserved.")
            continue
        if lowered == "tasks":
            _print_tasks(services)
            continue
        if lowered == "schedule":
            _print_schedule(services)
            continue
        if lowered == "confirm" or lowered.startswith("confirm "):
            arg = user_input[len("confirm") :].strip()
            try:
                print(f"Agent: {handle_confirm_command(services, arg)}")
            except AppError as exc:
                print(f"Agent: {exc.message}")
            continue
        if lowered == "activate":
            try:
                print(f"Agent: {handle_activate_command(services)}")
            except AppError as exc:
                print(f"Agent: {exc.message}")
            continue
        if lowered in {"automation", "feedback"}:
            _print_automation_status(services)
            continue
        if lowered == "stats":
            _print_daily_statistics(services)
            continue
        if lowered == "report" or lowered.startswith("report "):
            arg = user_input[len("report") :].strip()
            _print_daily_report(services, arg)
            continue

        if lowered == "retry":
            if last_retryable is None:
                print("Agent: Nothing to retry.")
                continue
            turn_id = last_retryable["turn_id"]
            prompt_text = last_retryable["user_input"]
        else:
            turn_id = str(uuid4())
            prompt_text = user_input

        try:
            response = agent.run(prompt_text, turn_id=turn_id)
            last_outcome = agent.planning_session.state.last_outcome
            if (
                last_outcome
                and not last_outcome.get("success", True)
                and last_outcome.get("code")
                in {"RATE_LIMIT", "API_CONNECTION_ERROR", "DB_BUSY"}
            ):
                last_retryable = {"turn_id": turn_id, "user_input": prompt_text}
            else:
                last_retryable = None
            print(f"\nAgent: {response}")
        except AppError as exc:
            corr_id = turn_id[:8]
            print(f"\nAgent: {exc.message} (Ref: {corr_id})")
        except Exception:
            corr_id = turn_id[:8]
            print(f"\nAgent: An unexpected error occurred. (Ref: {corr_id})")


if __name__ == "__main__":
    main()
