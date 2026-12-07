"""Streamlit UI for the Intelligent Daily Productivity Agent (Phase 6)."""

from __future__ import annotations

from uuid import uuid4
from zoneinfo import ZoneInfo

import streamlit as st

from agent import ProductivityAgent
from core.errors import AppError
from core.factory import build_mail_transport, create_app_services
from core.logging_utils import get_logger, log_event
from models.schedule import ScheduleStatus
from utils.time_parser import format_time_12h

_LOGGER = get_logger("productivity_agent.app")


def _format_minutes_summary(total_minutes: int) -> str:
    hours, mins = divmod(total_minutes, 60)
    return f"{hours}h {mins:02d}m ({total_minutes} min)"


def _format_local_dt(dt_utc, tz_name: str) -> str:
    if dt_utc is None:
        return "—"
    return dt_utc.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %I:%M %p")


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
        report_service=services.report_service,
        clock=clock,
    )
    st.session_state.chat_history = []
    st.session_state.last_retryable_turn = None

if "agent" not in st.session_state:
    st.session_state.agent = ProductivityAgent(
        task_service=services.task_service,
        schedule_service=services.schedule_service,
        report_service=services.report_service,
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
    st.caption(f"Phase 6 · {clock.timezone_name}")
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

    st.divider()
    auto_settings = services.automation_settings
    eff_llm = services.feedback_service.effective_email_llm_enabled()
    st.markdown("**Automation & Feedback**")
    st.caption(
        f"Enabled: `{auto_settings.automation_enabled}` · "
        f"Transport: `{auto_settings.mail_transport}` · "
        f"Level: `{auto_settings.feature_level}` · "
        f"Email LLM: `{eff_llm}`"
    )
    st.caption(
        "Phase 5 sends scheduled reminders and silently processes correlated email replies "
        "before 11:59 PM local time. Automated daily reporting is not active yet."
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

    task_tab, schedule_tab, automation_tab, report_tab = st.tabs(
        ["Task list", "Daily schedule", "Automation & Delivery", "Daily Report"]
    )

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
                    "Status": (
                        "in scheduled window"
                        if task.status.value == "in_progress"
                        else task.status.value
                    ),
                    "Feedback": task.feedback or "",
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
                        f"({format_time_12h(now_local_t)}). Earlier reminders will be skipped as stale "
                        "if enrolled."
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

                enroll_checked = False
                if services.automation_settings.automation_enabled:
                    enroll_checked = st.checkbox(
                        "Enroll today's schedule in reminder automation (10 min before each task)",
                        value=True,
                        key=f"enroll_{rendered_id}",
                    )
                else:
                    st.caption(
                        "Automation enrollment is disabled (`AUTOMATION_ENABLED=false`)."
                    )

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
                                enroll_automation=enroll_checked,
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

    with automation_tab:
        overview = services.automation_service.get_today_overview()
        auto_day = overview["day"]
        health = overview["health"]
        outbox_items = overview["outbox"]
        unknown_items = overview["unknown_outbox"]
        mismatches = overview["mismatches"]
        gmail_auth = overview["gmail_auth"]
        auto_cfg = overview["settings"]

        for mismatch in mismatches:
            st.error(f"Configuration mismatch: {mismatch}")

        if not gmail_auth["ready"]:
            st.warning(f"Gmail OAuth status: {gmail_auth['message']}")

        if auto_day is None:
            st.info(
                "Today's schedule is not enrolled in reminder automation."
            )
            if (
                schedule is not None
                and schedule.status == ScheduleStatus.CONFIRMED
                and auto_cfg.automation_enabled
            ):
                if st.button(
                    "Activate Reminder Automation for Today",
                    type="primary",
                    key=f"activate_{schedule.id}",
                ):
                    try:
                        services.automation_service.activate_confirmed_today()
                        st.rerun()
                    except AppError as exc:
                        st.error(exc.message)
        else:
            st.success(
                f"Enrolled ({auto_day.enrollment_status.value}) · "
                f"Transport: `{auto_day.transport_mode.value}` · "
                f"Level: `{auto_day.feature_level}` · "
                f"Cutoff: `{_format_local_dt(auto_day.cutoff_utc, auto_day.timezone)}`"
            )
            if auto_day.frozen_at is not None:
                st.info(
                    f"Day frozen at {_format_local_dt(auto_day.frozen_at, auto_day.timezone)} "
                    f"({auto_day.freeze_reason or 'cutoff'})."
                )

        if health is None:
            st.caption(
                "Worker status: no ticks recorded yet. Start separately via `python -m worker`."
            )
        else:
            stale_threshold_sec = max(30, auto_cfg.tick_interval_seconds * 3)
            last_hb = health.last_tick_finished_utc
            age_sec = (
                (clock.now_utc() - last_hb).total_seconds()
                if last_hb is not None
                else None
            )
            hb_label = _format_local_dt(last_hb, clock.timezone_name)
            st.write(
                f"**Worker:** `{health.worker_status.value}` · "
                f"**Last tick:** {hb_label} · "
                f"**Sent/Skipped/Failed:** {health.emails_sent_total}/"
                f"{health.emails_skipped_total}/{health.emails_failed_total}"
            )
            if age_sec is not None and age_sec > stale_threshold_sec:
                st.warning(
                    f"Worker heartbeat is stale ({int(age_sec)}s old). "
                    "Ensure `python -m worker` is running for timely reminders."
                )
            if health.last_error_code:
                st.caption(
                    f"Last worker notice: `{health.last_error_code}` — {health.last_error_detail or ''}"
                )

        st.markdown("**Delivery Queue (Today)**")
        if not outbox_items:
            st.caption("No outbox emails queued for today yet.")
        else:
            outbox_rows = [
                {
                    "Kind": item.mail_kind.value,
                    "State": item.state.value,
                    "Due (Local)": _format_local_dt(item.due_at_utc, clock.timezone_name),
                    "Attempts": item.attempts,
                    "Sent (Local)": _format_local_dt(item.sent_at_utc, clock.timezone_name),
                    "Error": item.last_error_code or "",
                }
                for item in outbox_items
            ]
            st.dataframe(outbox_rows, hide_index=True, width="stretch")

        if unknown_items:
            st.warning(
                f"{len(unknown_items)} message(s) have uncertain delivery (`unknown`) and require reconciliation or operator review."
            )
            for u_item in unknown_items:
                with st.container(border=True):
                    st.write(
                        f"**{u_item.mail_kind.value}** ({u_item.local_date.isoformat()}) · "
                        f"Transport: `{u_item.transport_mode.value}`"
                    )
                    st.caption(u_item.last_error_detail or "Send outcome uncertain.")
                    c1, c2, c3 = st.columns(3)
                    with c1:
                        if st.button("Reconcile Sent", key=f"reconcile_{u_item.id}"):
                            try:
                                transport = build_mail_transport(auto_cfg, clock=clock)
                                res = services.outbox_service.operator_reconcile_unknown(
                                    u_item.id, transport
                                )
                                st.info(res["message"])
                                st.rerun()
                            except AppError as exc:
                                st.error(exc.message)
                    with c2:
                        ack = st.checkbox(
                            "Acknowledge duplicate risk",
                            key=f"ack_dup_{u_item.id}",
                        )
                        if st.button(
                            "Retry Send",
                            disabled=not ack,
                            key=f"retry_unk_{u_item.id}",
                        ):
                            try:
                                services.outbox_service.operator_retry_unknown(
                                    u_item.id,
                                    duplicate_risk_acknowledged=ack,
                                )
                                st.rerun()
                            except AppError as exc:
                                st.error(exc.message)
                    with c3:
                        if st.button("Mark Abandoned", key=f"abandon_{u_item.id}"):
                            try:
                                services.outbox_service.operator_mark_unknown_abandoned(
                                    u_item.id
                                )
                                st.rerun()
                            except AppError as exc:
                                st.error(exc.message)

        st.divider()
        st.markdown("**Asynchronous Email Feedback & Consent (Phase 5)**")
        eff_llm_consent = overview["email_llm_enabled_effective"]
        st.caption(
            "When Email-to-Groq LLM extraction is enabled, only extracted non-quoted reply text "
            "and task names for correlated threads are sent to Groq (never full mailboxes or attachments). "
            "When disabled, strict syntax such as `TaskName: completed` still works."
        )
        consent_col1, consent_col2 = st.columns([2, 1])
        with consent_col1:
            st.write(
                f"Natural-language Email LLM consent: "
                f"**{'Enabled' if eff_llm_consent else 'Disabled (strict syntax only)'}**"
            )
        with consent_col2:
            toggle_label = (
                "Revoke Email LLM Consent"
                if eff_llm_consent
                else "Grant Email LLM Consent"
            )
            if st.button(toggle_label, key="toggle_email_llm_consent"):
                services.feedback_repository.set_email_llm_consent(
                    not eff_llm_consent,
                    now_utc=clock.now_utc(),
                )
                st.rerun()

        inbound_items = overview["inbound_messages"]
        audit_events = overview["feedback_events"]

        st.markdown("**Inbound Reply Processing (Today)**")
        if not inbound_items:
            st.caption("No inbound replies recorded for today yet.")
        else:
            inb_rows = [
                {
                    "State": item.state.value,
                    "Sender": item.sender_email,
                    "Received (Local)": _format_local_dt(
                        item.provider_internal_date_utc, clock.timezone_name
                    ),
                    "Code": item.reason_code or "",
                    "Summary": item.reason_detail or "",
                }
                for item in inbound_items
            ]
            st.dataframe(inb_rows, hide_index=True, width="stretch")

        st.markdown("**Feedback Audit History (Today)**")
        if not audit_events:
            st.caption("No task feedback updates audited for today yet.")
        else:
            task_names = {t.id: t.name for t in tasks}
            audit_rows = [
                {
                    "Task": task_names.get(ev.task_id, ev.task_id[:8]),
                    "Disposition": ev.event_disposition.value,
                    "Outcome": ev.outcome.value,
                    "Transition": f"{ev.before_status} -> {ev.after_status}",
                    "Note": ev.feedback_note or "",
                    "Applied (Local)": _format_local_dt(
                        ev.applied_at_utc, clock.timezone_name
                    ),
                }
                for ev in audit_events
            ]
            st.dataframe(audit_rows, hide_index=True, width="stretch")

    with report_tab:
        report_overview = services.report_service.get_report_overview(today)
        live_metrics = report_overview["live_metrics"]
        report_state = report_overview["state"]
        versions = report_overview["versions"]

        st.markdown("**Live Daily Productivity Statistics (Deterministic)**")
        r1, r2, r3, r4 = st.columns(4)
        r1.metric("Completion Rate", live_metrics.completion_rate_pct)
        r2.metric(
            "Completed Tasks",
            f"{live_metrics.completed_count}/{live_metrics.planned_count}",
        )
        r3.metric(
            "Planned Min Completed",
            f"{live_metrics.completed_planned_minutes}m",
        )
        r4.metric(
            "Feedback Coverage",
            live_metrics.confirmed_feedback_coverage_pct,
        )
        st.caption(
            f"Planned minutes completed reflect scheduled durations of completed tasks only "
            f"(not tracked focus time). Partially completed: {live_metrics.partially_completed_count}, "
            f"Incomplete: {live_metrics.incomplete_count}, Unconfirmed: {live_metrics.unconfirmed_count}."
        )

        st.divider()
        eff_report_llm = report_overview["report_llm_enabled_effective"]
        rc1, rc2 = st.columns([2, 1])
        with rc1:
            st.write(
                f"Optional Report LLM Narrative consent: "
                f"**{'Enabled (strictly grounded)' if eff_report_llm else 'Disabled (deterministic narrative)'}**"
            )
        with rc2:
            r_toggle_label = (
                "Revoke Report LLM Consent"
                if eff_report_llm
                else "Grant Report LLM Consent"
            )
            if st.button(r_toggle_label, key="toggle_report_llm_consent"):
                services.report_repository.set_report_llm_consent(
                    not eff_report_llm,
                    updated_at_utc=clock.now_utc(),
                )
                st.rerun()

        st.divider()
        st.markdown(f"**Daily Report State:** `{report_state.value}`")
        if not versions:
            st.info(
                "No daily report version generated yet. Reports are created automatically after "
                "your last scheduled task ends (with confirmed feedback or 15-minute grace) and "
                "finalized at 23:59 local cutoff."
            )
        else:
            version_numbers = [v.version for v in versions]
            selected_ver_num = st.selectbox(
                "Inspect report version",
                options=version_numbers,
                index=len(version_numbers) - 1,
                format_func=lambda vn: f"v{vn}",
                key="selected_report_version",
            )
            sel_overview = services.report_service.get_report_overview(
                today, version=selected_ver_num
            )
            sel_ver = sel_overview["selected_version"]
            sel_md = sel_overview["markdown"]

            ver_rows = [
                {
                    "Version": f"v{v.version}",
                    "Final": "Yes" if v.is_final_version else "No",
                    "Reason": v.generation_reason.value,
                    "Narrative Source": v.narrative_source,
                    "Created (Local)": _format_local_dt(
                        v.created_at_utc, clock.timezone_name
                    ),
                }
                for v in versions
            ]
            st.dataframe(ver_rows, hide_index=True, width="stretch")

            if sel_ver is not None and sel_md is not None:
                st.markdown(sel_md)
                st.download_button(
                    "Download Report (.md)",
                    data=sel_md,
                    file_name=f"productivity_report_{today.isoformat()}_v{sel_ver.version}.md",
                    mime="text/markdown",
                    key=f"download_report_v{sel_ver.version}",
                )
