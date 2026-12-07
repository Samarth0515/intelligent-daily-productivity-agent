"""Read-only tools for grounded daily productivity statistics and persisted reports."""

from __future__ import annotations

from langchain_core.tools import tool

from core.errors import ErrorCode
from core.tool_result import error_result, ok_result, result_from_exception
from models.report import ReportState
from models.tool_inputs import GetDailyReportInput, GetDailyStatisticsInput
from services.report_service import ReportService


def build_report_tools(report_service: ReportService):
    @tool(args_schema=GetDailyStatisticsInput)
    def get_daily_statistics() -> str:
        """Read-only tool returning deterministic today statistics and task status breakdown."""
        try:
            metrics = report_service.get_live_statistics()
            return ok_result(
                code="OK",
                message=(
                    f"Statistics for {metrics.local_date.isoformat()}: "
                    f"{metrics.completed_count}/{metrics.planned_count} completed "
                    f"({metrics.completion_rate_pct}), "
                    f"{metrics.completed_planned_minutes} planned minutes completed."
                ),
                data={
                    "metrics": metrics.model_dump(mode="json"),
                    "completed_planned_minutes_note": (
                        "Planned block minutes of completed tasks only; not actual tracked focus time."
                    ),
                },
            )
        except Exception as exc:
            return result_from_exception(exc)

    @tool(args_schema=GetDailyReportInput)
    def get_daily_report(version: int = 0) -> str:
        """Read-only tool returning today's persisted daily report (version=0 for latest)."""
        try:
            requested_ver = int(version) if version and version > 0 else None
            overview = report_service.get_report_overview(version=requested_ver)
            state: ReportState = overview["state"]

            if state == ReportState.NOT_GENERATED:
                live = overview["live_metrics"]
                return ok_result(
                    code="REPORT_NOT_GENERATED",
                    message=(
                        f"No daily report has been generated yet for {live.local_date.isoformat()}."
                    ),
                    data={
                        "state": state.value,
                        "versions_count": 0,
                        "live_metrics": live.model_dump(mode="json"),
                    },
                )

            selected = overview["selected_version"]
            if selected is None:
                return error_result(
                    code=ErrorCode.NOT_FOUND.value,
                    message=f"Daily report version {version} was not found.",
                    data={
                        "available_versions": [v.version for v in overview["versions"]],
                    },
                )

            report = overview["report"]
            return ok_result(
                code="OK",
                message=(
                    f"Daily report v{selected.version} ({state.value}) for "
                    f"{selected.local_date.isoformat()}."
                ),
                data={
                    "state": state.value,
                    "current_version": report.current_version if report else selected.version,
                    "version": selected.version,
                    "is_final_version": selected.is_final_version,
                    "generation_reason": selected.generation_reason.value,
                    "narrative_source": selected.narrative_source,
                    "narrative_summary": selected.narrative_summary,
                    "suggestions": selected.suggestions,
                    "metrics": selected.metrics.model_dump(mode="json"),
                    "markdown": overview["markdown"],
                    "available_versions": [v.version for v in overview["versions"]],
                },
            )
        except Exception as exc:
            return result_from_exception(exc)

    return [get_daily_statistics, get_daily_report]
