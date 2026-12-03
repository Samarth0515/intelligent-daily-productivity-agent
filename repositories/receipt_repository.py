"""Transactional operation receipt repository for idempotent replays."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from core.errors import IdempotencyConflictError
from database.connection import read_connection, write_connection


def canonical_request_hash(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hash of normalized request arguments."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ReceiptRepository:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = db_path

    def get_by_operation_id(
        self,
        operation_id: str,
        connection: Connection | None = None,
    ) -> dict[str, Any] | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_by_operation_id(operation_id, conn)

        row = connection.execute(
            """
            SELECT operation_id, operation_type, request_hash, schedule_date, status, result_json, created_at
            FROM operation_receipts
            WHERE operation_id = ?
            """,
            (operation_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "operation_id": row["operation_id"],
            "operation_type": row["operation_type"],
            "request_hash": row["request_hash"],
            "schedule_date": row["schedule_date"],
            "status": row["status"],
            "result": json.loads(row["result_json"]),
            "created_at": row["created_at"],
        }

    def check_replay(
        self,
        operation_id: str,
        request_hash: str,
        connection: Connection,
    ) -> dict[str, Any] | None:
        """Return prior result on matching replay, or raise on payload mismatch."""
        existing = self.get_by_operation_id(operation_id, connection)
        if existing is None:
            return None
        if existing["request_hash"] != request_hash:
            raise IdempotencyConflictError(
                "Operation ID was already used with different parameters.",
                details={"operation_id": operation_id},
            )
        return existing["result"]

    def save_receipt(
        self,
        *,
        operation_id: str,
        operation_type: str,
        request_hash: str,
        schedule_date: date | None,
        status: str,
        result_dict: dict[str, Any],
        created_at: datetime | None = None,
        connection: Connection | None = None,
    ) -> None:
        if connection is None:
            with write_connection(self.db_path) as conn:
                self.save_receipt(
                    operation_id=operation_id,
                    operation_type=operation_type,
                    request_hash=request_hash,
                    schedule_date=schedule_date,
                    status=status,
                    result_dict=result_dict,
                    created_at=created_at,
                    connection=conn,
                )
                return

        ts = (created_at or datetime.now(timezone.utc)).isoformat()
        connection.execute(
            """
            INSERT INTO operation_receipts (
                operation_id,
                operation_type,
                request_hash,
                schedule_date,
                status,
                result_json,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                operation_id,
                operation_type,
                request_hash,
                schedule_date.isoformat() if schedule_date else None,
                status,
                json.dumps(result_dict, default=str),
                ts,
            ),
        )
