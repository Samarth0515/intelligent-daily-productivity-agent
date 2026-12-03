"""Streamlit UI for the Intelligent Daily Productivity Agent (Phase 3)."""

from __future__ import annotations

from uuid import uuid4

import streamlit as st

from agent import ProductivityAgent
from core.errors import AppError
from core.factory import create_app_services
from core.logging_utils import get_logger, log_event
from models.schedule import ScheduleStatus
from utils.time_parser import format_time_12h

_LOGGER = get_logger("productivity_agent.app")


def _format_minutes_summary(total_minutes: int) -> str:
    hours, mins = divmod(total_minutes, 60)
    return f"{hours}h {mins:02d}m ({total_minutes} min)"


st.set_page_config(
    page_title="Daily Productivity Agent",
    page_icon="📅",
    layout="wide",
)

services = create_app_services()
clock = services.clock
today = clock.today()

# ----------------------------------------
# Session state initialization & rollover
# ----------------------------------------

if "session_date" not in st.session_state:
    st.session_state.session_date = today

if st.session_state.session_date != today:
    st.session_state.session_date = today
    st.session_state.agent = ProductivityAgent(
        task_service=services.task_service,
        schedule_service=services.schedule_service,
        clock=clock,
    )
    st.session_state.chat_history = []
    st.session_state.last_retryable_turn = None

if "agent" not in st.session_state:
    st.session_state.agent = ProductivityAgent(
        task_service=services.task_service,
        schedule_service=services.schedule_service,
        clock=clock,
    )

if "chat_history" not in st.session_state:
    st.session_state.chat_history = []

if "last_retryable_turn" not in st.session_state:
    st.session_state.last_retryable_turn = None

# ----------------------------------------
# Sidebar
# ----------------------------------------

with st.sidebar:
    st.title("Productivity Agent")
    st.caption(f"Phase 3 · {clock.timezone_name}")
    st.write(today.strftime("%A, %d %B %Y"))
    st.divider()

    if st.button("New conversation", width="stretch"):
        st.session_state.agent.reset_conversation()
        st.session_state.chat_history = []
        st.session_state.last_retryable_turn = None
        st.rerun()

    st.caption(
        "Starting a new conversation clears chat working memory "
        "without deleting your saved tasks, window, or schedule."
    )

# ----------------------------------------
# Header
# ----------------------------------------

st.title("📅 Intelligent Daily Productivity Agent")
st.caption(
    "Plan your day, capture exact preferences, and review your deterministic daily schedule."
)

chat_column, dashboard_column = st.columns([1.1, 1])

# ----------------------------------------
# Chat interface
# ----------------------------------------

with chat_column:
    st.subheader("AI Assistant")
    chat_container = st.container(height=500)

    with chat_container:
        if not st.session_state.chat_history:
            with st.chat_message("assistant"):
                st.write(
                    "Hello! Tell me your tasks for today, their durations, "
                    "and any exact start times you want."
                )

        for message in st.session_state.chat_history:
            with st.chat_message(message["role"]):
                st.markdown(message["content"])

    retry_payload = st.session_state.last_retryable_turn
    if retry_payload is not None:
        if st.button("Retry last request", key="retry_last_turn", width="content"):
            turn_id = retry_payload["turn_id"]
            retry_input = retry_payload["user_input"]
            try:
                response = st.session_state.agent.run(
                    retry_input, turn_id=turn_id
                )
                last_exec = st.session_state.agent.last_execution
                last_outcome = st.session_state.agent.planning_session.state.last_outcome
                if last_outcome and not last_outcome.get("success", True):
                    is_retryable_code = last_outcome.get("code") in {
                        "RATE_LIMIT",
                        "API_CONNECTION_ERROR",
                        "DB_BUSY",
                    }
                    if not is_retryable_code:
                        st.session_state.last_retryable_turn = None
                else:
                    st.session_state.last_retryable_turn = None
            except AppError as exc:
                corr_id = turn_id[:8]
                log_event(_LOGGER, "ui_retry_app_error", correlation_id=corr_id, code=exc.code.value)
                response = f"{exc.message} (Ref: `{corr_id}`)"
            except Exception as exc:
                corr_id = turn_id[:8]
                log_event(_LOGGER, "ui_retry_unexpected_error", correlation_id=corr_id, error_type=type(exc).__name__)
                response = f"An unexpected error occurred while retrying. (Ref: `{corr_id}`)"

            st.session_state.chat_history.append(
                {"role": "assistant", "content": response}
            )
            st.rerun()

    user_input = st.chat_input("Tell me your tasks or scheduling preferences...")

    if user_input:
        turn_id = str(uuid4())
        st.session_state.chat_history.append({"role": "user", "content": user_input})

        with chat_container:
            with st.chat_message("user"):
                st.markdown(user_input)

            with st.chat_message("assistant"):
                with st.spinner("Agent is working..."):
                    try:
                        response = st.session_state.agent.run(
                            user_input, turn_id=turn_id
                        )
                        last_outcome = (
                            st.session_state.agent.planning_session.state.last_outcome
                        )
                        if (
                            last_outcome
                            and not last_outcome.get("success", True)
                            and last_outcome.get("code")
                            in {"RATE_LIMIT", "API_CONNECTION_ERROR", "DB_BUSY"}
                        ):
                            st.session_state.last_retryable_turn = {
                                "turn_id": turn_id,
                                "user_input": user_input,
                            }
                        else:
                            st.session_state.last_retryable_turn = None
                    except AppError as exc:
                        corr_id = turn_id[:8]
                        log_event(
                            _LOGGER,
                            "ui_agent_app_error",
                            correlation_id=corr_id,
                            code=exc.code.value,
                        )
                        response = f"{exc.message} (Ref: `{corr_id}`)"
                        if exc.retryable:
                            st.session_state.last_retryable_turn = {
                                "turn_id": turn_id,
                                "user_input": user_input,
                            }
                    except Exception as exc:
                        corr_id = turn_id[:8]
                        log_event(
                            _LOGGER,
                            "ui_agent_unexpected_error",
                            correlation_id=corr_id,
                            error_type=type(exc).__name__,
                        )
                        response = (
                            "The assistant encountered an unexpected error. "
                            f"Please try again. (Ref: `{corr_id}`)"
                        )

                st.markdown(response)

        st.session_state.chat_history.append({"role": "assistant", "content": response})

# ----------------------------------------
# Dashboard (Read AFTER agent turn)
# ----------------------------------------

with dashboard_column:
    tasks = services.task_service.get_tasks()
    schedule = services.schedule_service.get_schedule()
    planning_window = services.schedule_service.get_planning_window()

    total_minutes = sum(task.duration_minutes for task in tasks)

    st.subheader("Today's overview")

    metric1, metric2, metric3 = st.columns(3)
    metric1.metric("Tasks", len(tasks))
    metric2.metric("Planned time", _format_minutes_summary(total_minutes))
    metric3.metric(
        "Schedule",
        schedule.status.value.title() if schedule else "Not created",
    )

    if planning_window and planning_window.start_time and planning_window.end_time:
        st.caption(
            f"Saved planning window: "
            f"{format_time_12h(planning_window.start_time)} – "
            f"{format_time_12h(planning_window.end_time)}"
        )

    task_tab, schedule_tab = st.tabs(["Task list", "Daily schedule"])

    with task_tab:
        if not tasks:
            st.info("No tasks added yet.")
        else:
            task_rows = [
                {
                    "Task": task.name,
                    "Duration (min)": task.duration_minutes,
                    "Preferred Time": (
                        format_time_12h(task.preferred_start_time)
                        if task.preferred_start_time is not None
                        else "Flexible"
                    ),
                    "Status": task.status.value,
                }
                for task in tasks
            ]
            st.dataframe(
                task_rows,
                hide_index=True,
                width="stretch",
            )

    with schedule_tab:
        if schedule is None:
            st.info(
                "No active draft schedule. Ask the assistant to build your daily schedule"
                + (
                    " (any previous draft was cleared when tasks changed)."
                    if tasks and planning_window
                    else "."
                )
            )
        else:
            st.write(
                f"**Available window:** "
                f"{format_time_12h(schedule.start_time)} – "
                f"{format_time_12h(schedule.end_time)} · "
                f"**Free time:** {schedule.free_minutes} min"
            )

            if schedule.status == ScheduleStatus.DRAFT:
                if schedule.legacy_unverified:
                    st.error(
                        "Legacy unverified draft: please regenerate your schedule "
                        "with explicit task preferences before confirming."
                    )
                else:
                    st.warning("Draft schedule — review carefully before confirming.")

                now_local_t = clock.local_time()
                past_tasks = [
                    item
                    for item in schedule.tasks
                    if item.start_time < now_local_t
                ]
                if past_tasks:
                    st.info(
                        f"{len(past_tasks)} task(s) in this draft start before the current time "
                        f"({format_time_12h(now_local_t)}). Phase 3 allows reviewing earlier slots "
                        "and does not schedule retroactive reminders."
                    )
            elif schedule.status == ScheduleStatus.CONFIRMED:
                st.success("Schedule confirmed and locked.")
            else:
                st.info("This day's schedule has ended and is locked.")

            schedule_list_container = st.container(height=420)
            with schedule_list_container:
                for item in schedule.tasks:
                    with st.container(border=True):
                        st.markdown(f"**{item.task_name}**")
                        st.write(
                            f"{format_time_12h(item.start_time)} – {format_time_12h(item.end_time)}"
                        )
                        st.caption(
                            f"{item.duration_minutes} minutes"
                            + (
                                " · Preferred slot"
                                if item.is_preferred
                                else " · Automatically allocated"
                            )
                        )

            if schedule.status == ScheduleStatus.DRAFT:
                st.caption(
                    "Once confirmed, tasks and schedule times cannot be modified."
                )
                rendered_id = schedule.id
                rendered_date = schedule.schedule_date

                if st.button(
                    "Confirm Schedule",
                    type="primary",
                    width="content",
                    disabled=schedule.legacy_unverified,
                    key=f"confirm_{rendered_id}",
                ):
                    try:
                        confirmed, already_confirmed = (
                            services.schedule_service.confirm_schedule(
                                rendered_id,
                                expected_date=rendered_date,
                            )
                        )
                        if already_confirmed:
                            st.info("This schedule was already confirmed.")
                        st.rerun()
                    except AppError as exc:
                        corr_id = str(uuid4())[:8]
                        log_event(
                            _LOGGER,
                            "ui_confirm_failed",
                            correlation_id=corr_id,
                            code=exc.code.value,
                        )
                        st.error(f"{exc.message} (Ref: {corr_id})")
                    except Exception as exc:
                        corr_id = str(uuid4())[:8]
                        log_event(
                            _LOGGER,
                            "ui_confirm_unexpected",
                            correlation_id=corr_id,
                            error_type=type(exc).__name__,
                        )
                        st.error(f"Could not confirm schedule. (Ref: {corr_id})")
