"""Persistence repository for Phase 6 daily reports, immutable versions, and LLM consent."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from sqlite3 import Connection

from core.errors import ErrorCode, ReportFinalizedError
from database.connection import read_connection, write_connection
from models.report import DailyReport, ReportState, ReportVersion
from utils.clock import format_utc_iso


class ReportRepository:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = db_path

    def get_daily_report(
        self,
        schedule_id: str,
        connection: Connection | None = None,
    ) -> DailyReport | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_daily_report(schedule_id, conn)

        row = connection.execute(
            "SELECT * FROM daily_reports WHERE schedule_id = ?",
            (schedule_id,),
        ).fetchone()
        return DailyReport.from_row(row) if row is not None else None

    def get_daily_report_by_date(
        self,
        local_date: date,
        connection: Connection | None = None,
    ) -> DailyReport | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_daily_report_by_date(local_date, conn)

        row = connection.execute(
            "SELECT * FROM daily_reports WHERE local_date = ?",
            (local_date.isoformat(),),
        ).fetchone()
        return DailyReport.from_row(row) if row is not None else None

    def list_versions(
        self,
        schedule_id: str,
        connection: Connection | None = None,
    ) -> list[ReportVersion]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_versions(schedule_id, conn)

        rows = connection.execute(
            """
            SELECT * FROM report_versions
            WHERE schedule_id = ?
            ORDER BY version ASC
            """,
            (schedule_id,),
        ).fetchall()
        return [ReportVersion.from_row(r) for r in rows]

    def list_versions_by_date(
        self,
        local_date: date,
        connection: Connection | None = None,
    ) -> list[ReportVersion]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_versions_by_date(local_date, conn)

        rows = connection.execute(
            """
            SELECT * FROM report_versions
            WHERE local_date = ?
            ORDER BY version ASC
            """,
            (local_date.isoformat(),),
        ).fetchall()
        return [ReportVersion.from_row(r) for r in rows]

    def get_version(
        self,
        schedule_id: str,
        version: int,
        connection: Connection | None = None,
    ) -> ReportVersion | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_version(schedule_id, version, conn)

        row = connection.execute(
            """
            SELECT * FROM report_versions
            WHERE schedule_id = ? AND version = ?
            """,
            (schedule_id, version),
        ).fetchone()
        return ReportVersion.from_row(row) if row is not None else None

    def get_latest_version(
        self,
        schedule_id: str,
        connection: Connection | None = None,
    ) -> ReportVersion | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_latest_version(schedule_id, conn)

        row = connection.execute(
            """
            SELECT * FROM report_versions
            WHERE schedule_id = ?
            ORDER BY version DESC
            LIMIT 1
            """,
            (schedule_id,),
        ).fetchone()
        return ReportVersion.from_row(row) if row is not None else None

    def append_version_in_txn(
        self,
        report: DailyReport,
        version: ReportVersion,
        connection: Connection,
    ) -> tuple[DailyReport, ReportVersion]:
        """Atomically create/update parent daily_reports row and append one immutable version."""
        existing = self.get_daily_report(report.schedule_id, connection=connection)
        if existing is not None and existing.state == ReportState.FINALIZED:
            raise ReportFinalizedError(
                ErrorCode.REPORT_FINALIZED,
                f"Daily report for {report.local_date.isoformat()} is already finalized.",
            )

        cutoff_str = format_utc_iso(report.cutoff_utc)
        initial_state = (
            ReportState.GENERATED.value
            if report.state == ReportState.FINALIZED
            else report.state.value
        )
        created_str = format_utc_iso(report.created_at_utc)
        updated_str = format_utc_iso(report.updated_at_utc)

        if existing is None:
            connection.execute(
                """
                INSERT INTO daily_reports (
                    schedule_id, local_date, state, current_version,
                    latest_meaningful_digest, cutoff_utc, finalized_at_utc,
                    created_at_utc, updated_at_utc
                )
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    report.schedule_id,
                    report.local_date.isoformat(),
                    initial_state,
                    report.current_version,
                    report.latest_meaningful_digest,
                    cutoff_str,
                    created_str,
                    updated_str,
                ),
            )
        else:
            connection.execute(
                """
                UPDATE daily_reports
                SET
                    state = ?,
                    current_version = ?,
                    latest_meaningful_digest = ?,
                    finalized_at_utc = NULL,
                    updated_at_utc = ?
                WHERE schedule_id = ?
                """,
                (
                    initial_state,
                    report.current_version,
                    report.latest_meaningful_digest,
                    updated_str,
                    report.schedule_id,
                ),
            )

        connection.execute(
            """
            INSERT INTO report_versions (
                id, schedule_id, local_date, version, is_final_version,
                generation_reason, meaningful_digest, metrics_json,
                narrative_summary, suggestions_json, narrative_source,
                trigger_inbound_id, feedback_event_ids_json, created_at_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version.id,
                version.schedule_id,
                version.local_date.isoformat(),
                version.version,
                1 if version.is_final_version else 0,
                version.generation_reason.value,
                version.meaningful_digest,
                version.metrics.model_dump_json(),
                version.narrative_summary,
                json.dumps(version.suggestions, ensure_ascii=False),
                version.narrative_source,
                version.trigger_inbound_id,
                json.dumps(version.feedback_event_ids, ensure_ascii=False),
                format_utc_iso(version.created_at_utc),
            ),
        )

        if report.state == ReportState.FINALIZED:
            finalized_str = format_utc_iso(report.finalized_at_utc or report.updated_at_utc)
            connection.execute(
                """
                UPDATE daily_reports
                SET
                    state = 'finalized',
                    finalized_at_utc = ?,
                    updated_at_utc = ?
                WHERE schedule_id = ?
                """,
                (finalized_str, updated_str, report.schedule_id),
            )

        saved_report = self.get_daily_report(report.schedule_id, connection=connection)
        saved_version = self.get_version(
            version.schedule_id, version.version, connection=connection
        )
        assert saved_report is not None and saved_version is not None
        return saved_report, saved_version

    def finalize_existing_without_new_version_in_txn(
        self,
        schedule_id: str,
        *,
        finalized_at_utc: datetime,
        updated_at_utc: datetime,
        connection: Connection,
    ) -> DailyReport:
        """Transition existing generated daily_reports row to finalized without adding a duplicate version."""
        existing = self.get_daily_report(schedule_id, connection=connection)
        if existing is None:
            raise ValueError(f"Cannot finalize missing daily_reports row for {schedule_id}.")
        if existing.state == ReportState.FINALIZED:
            return existing

        connection.execute(
            """
            UPDATE daily_reports
            SET
                state = 'finalized',
                finalized_at_utc = ?,
                updated_at_utc = ?
            WHERE schedule_id = ?
            """,
            (
                format_utc_iso(finalized_at_utc),
                format_utc_iso(updated_at_utc),
                schedule_id,
            ),
        )
        refreshed = self.get_daily_report(schedule_id, connection=connection)
        assert refreshed is not None
        return refreshed

    def list_frozen_days_needing_finalization(
        self,
        min_feature_level: int = 6,
        connection: Connection | None = None,
    ) -> list[str]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_frozen_days_needing_finalization(
                    min_feature_level=min_feature_level, connection=conn
                )

        rows = connection.execute(
            """
            SELECT ad.schedule_id
            FROM automation_days ad
            WHERE ad.feature_level >= ?
              AND (ad.enrollment_status = 'frozen' OR ad.frozen_at IS NOT NULL)
              AND NOT EXISTS (
                  SELECT 1 FROM daily_reports dr
                  WHERE dr.schedule_id = ad.schedule_id
                    AND dr.state = 'finalized'
              )
            ORDER BY ad.local_date ASC, ad.schedule_id ASC
            """,
            (min_feature_level,),
        ).fetchall()
        return [str(r["schedule_id"]) for r in rows]

    def get_report_llm_consent(
        self,
        connection: Connection | None = None,
    ) -> bool | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_report_llm_consent(conn)

        row = connection.execute(
            "SELECT pref_value FROM automation_preferences WHERE pref_key = 'report_llm_consent'"
        ).fetchone()
        if row is None:
            return None
        return str(row["pref_value"]).strip().lower() in {"1", "true", "yes", "on"}

    def set_report_llm_consent(
        self,
        enabled: bool,
        updated_at_utc: datetime,
        connection: Connection | None = None,
    ) -> None:
        if connection is None:
            with write_connection(self.db_path) as conn:
                self.set_report_llm_consent(enabled, updated_at_utc, conn)
                return

        connection.execute(
            """
            INSERT INTO automation_preferences (pref_key, pref_value, updated_at_utc)
            VALUES ('report_llm_consent', ?, ?)
            ON CONFLICT(pref_key) DO UPDATE SET
                pref_value = excluded.pref_value,
                updated_at_utc = excluded.updated_at_utc
            """,
            ("true" if enabled else "false", format_utc_iso(updated_at_utc)),
        )
