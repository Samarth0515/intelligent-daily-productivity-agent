
import streamlit as st

from datetime import date

from agent import ProductivityAgent

from database.connection import initialize_database

from repositories.task_repository import TaskRepository
from repositories.schedule_repository import ScheduleRepository

from services.schedule_service import ScheduleService
from services.scheduling_engine import SchedulingEngine

from models.schedule import ScheduleStatus


# ----------------------------------------
# Page configuration
# ----------------------------------------

st.set_page_config(
    page_title="Daily Productivity Agent",
    page_icon="📅",
    layout="wide"
)

initialize_database()


# ----------------------------------------
# Session state
# ----------------------------------------

if "agent" not in st.session_state:
    st.session_state.agent = ProductivityAgent()

if "chat_history" not in st.session_state:
    st.session_state.chat_history = []


# ----------------------------------------
# Application services
# ----------------------------------------

task_repository = TaskRepository()

schedule_service = ScheduleService(
    repository=ScheduleRepository(),
    engine=SchedulingEngine()
)


# ----------------------------------------
# Sidebar
# ----------------------------------------

with st.sidebar:

    st.title("Productivity Agent")

    st.caption("Project 01 — Phase 3")

    st.write(
        date.today().strftime("%A, %d %B %Y")
    )

    st.divider()

    if st.button(
        "New conversation",
        use_container_width=True
    ):

        st.session_state.agent = ProductivityAgent()
        st.session_state.chat_history = []

        st.rerun()

    st.caption(
        "Starting a new conversation does not "
        "delete your stored tasks or schedule."
    )


# ----------------------------------------
# Main heading
# ----------------------------------------

st.title("📅 Intelligent Daily Productivity Agent")

st.caption(
    "Plan your day, manage tasks and build "
    "your daily schedule using AI."
)


# ----------------------------------------
# Two-column layout
# ----------------------------------------

chat_column, dashboard_column = st.columns(
    [1.1, 1]
)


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
                    "Hello! Tell me what you want "
                    "to accomplish today."
                )

        for message in st.session_state.chat_history:

            with st.chat_message(message["role"]):

                st.markdown(message["content"])


    user_input = st.chat_input(
        "Tell me your tasks or scheduling preferences..."
    )

    if user_input:

        st.session_state.chat_history.append({
            "role": "user",
            "content": user_input
        })

        with chat_container:

            with st.chat_message("user"):
                st.markdown(user_input)

            with st.chat_message("assistant"):

                with st.spinner("Agent is working..."):

                    try:

                        response = st.session_state.agent.run(
                            user_input
                        )

                    except Exception:

                        response = (
                            "The agent encountered an error. "
                            "Check the API connection and "
                            "current task state before retrying."
                        )

                st.markdown(response)

        st.session_state.chat_history.append({
            "role": "assistant",
            "content": response
        })


# ----------------------------------------
# Dashboard
# Read AFTER processing the agent request
# ----------------------------------------

with dashboard_column:

    tasks = task_repository.get_by_date(
        date.today()
    )

    schedule = schedule_service.get_schedule()

    total_minutes = sum(
        task.duration_minutes
        for task in tasks
    )

    st.subheader("Today's overview")

    metric1, metric2, metric3 = st.columns(3)

    metric1.metric(
        "Tasks",
        len(tasks)
    )

    metric2.metric(
        "Planned hours",
        f"{total_minutes / 60:.1f}"
    )

    metric3.metric(
        "Schedule",
        schedule.status.value.title()
        if schedule else "Not created"
    )

    task_tab, schedule_tab = st.tabs([
        "Task list",
        "Daily schedule"
    ])


    # ------------------------------------
    # Task list
    # ------------------------------------

    with task_tab:

        if not tasks:

            st.info(
                "No tasks added yet."
            )

        else:

            task_rows = [
                {
                    "Task": task.name,
                    "Duration (min)": task.duration_minutes,
                    "Status": task.status.value
                }
                for task in tasks
            ]

            st.dataframe(
                task_rows,
                hide_index=True,
                use_container_width=True
            )


    # ------------------------------------
    # Schedule visualization
    # ------------------------------------

    with schedule_tab:

        if schedule is None:

            st.info(
                "Ask the agent to create your daily schedule."
            )

        else:

            st.write(
                f"**Available time:** "
                f"{schedule.start_time.strftime('%I:%M %p')} "
                f"– "
                f"{schedule.end_time.strftime('%I:%M %p')}"
            )

            if schedule.status == ScheduleStatus.DRAFT:

                st.warning(
                    "Draft schedule — review before confirming."
                )

            else:

                st.success(
                    "Schedule confirmed and locked."
                )

            for task in schedule.tasks:

                with st.container(border=True):

                    st.markdown(
                        f"**{task.task_name}**"
                    )

                    start = task.start_time.strftime(
                        "%I:%M %p"
                    )

                    end = task.end_time.strftime(
                        "%I:%M %p"
                    )

                    st.write(f"{start} – {end}")

                    st.caption(
                        f"{task.duration_minutes} minutes"
                        + (
                            " · Preferred slot"
                            if task.is_preferred
                            else " · Automatically allocated"
                        )
                    )

            if schedule.status == ScheduleStatus.DRAFT:

                st.caption(
                    "Once confirmed, tasks and schedule "
                    "times cannot be modified."
                )

                if st.button(
                    "Confirm Schedule",
                    type="primary",
                    width='content',
                    key=f"confirm_{schedule.id}"
                ):

                    try:

                        schedule_service.confirm_schedule(
                            schedule.id
                        )

                        st.rerun()

                    except ValueError as exc:

                        st.error(str(exc))
