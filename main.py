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

    target_id = arg.strip()
    if not target_id:
        _print_schedule(services)
        if schedule.status != ScheduleStatus.DRAFT:
            return f"Schedule {schedule.id} is already {schedule.status.value}."
        if schedule.legacy_unverified:
            return "Cannot confirm legacy unverified draft. Regenerate it first."
        answer = input(f"Confirm reviewed schedule {schedule.id}? [y/N]: ").strip().lower()
        if answer not in {"y", "yes"}:
            return "Confirmation cancelled."
        target_id = schedule.id

    confirmed, already_confirmed = services.schedule_service.confirm_schedule(
        target_id, expected_date=schedule.schedule_date
    )
    if already_confirmed:
        return f"Schedule {confirmed.id} was already confirmed."
    return f"Schedule {confirmed.id} confirmed and locked."


def main() -> None:
    services = create_app_services()
    agent = ProductivityAgent(
        task_service=services.task_service,
        schedule_service=services.schedule_service,
        clock=services.clock,
    )

    print("=" * 55)
    print("Intelligent Daily Productivity Agent (Phase 3 CLI)")
    print("Commands: 'tasks', 'schedule', 'confirm [id]', 'new', 'retry', 'exit'")
    print("=" * 55)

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
