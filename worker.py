"""Standalone APScheduler 3.x background reminder worker entrypoint (Phase 4)."""

from __future__ import annotations

import argparse
import signal
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from apscheduler.schedulers.blocking import BlockingScheduler

from config import AutomationSettings
from core.errors import WorkerLeaseLostError
from core.factory import create_app_services, create_worker_runtime
from core.logging_utils import get_logger, log_event

_LOGGER = get_logger("productivity_agent.worker_cli")


def build_blocking_scheduler(
    runtime,
    *,
    tick_interval_seconds: int,
    stop_event: threading.Event | None = None,
) -> BlockingScheduler:
    """Create a configured APScheduler 3.x BlockingScheduler with serial coalesced ticks."""
    scheduler = BlockingScheduler(timezone=timezone.utc)
    tick_lock = threading.Lock()

    def _tick_job() -> None:
        if stop_event is not None and stop_event.is_set():
            return
        if not tick_lock.acquire(blocking=False):
            return
        try:
            runtime.run_once()
        except WorkerLeaseLostError as exc:
            log_event(_LOGGER, "worker_lease_lost_stopping", detail=str(exc))
            if stop_event is not None:
                stop_event.set()
            try:
                scheduler.shutdown(wait=False)
            except Exception:
                pass
        finally:
            tick_lock.release()

    scheduler.add_job(
        _tick_job,
        trigger="interval",
        seconds=tick_interval_seconds,
        id="productivity_worker_tick",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=30,
        next_run_time=datetime.now(timezone.utc),
    )
    return scheduler


def _print_status(db_path: Path | None) -> int:
    services = create_app_services(db_path=db_path, init_db=True)
    overview = services.automation_service.get_today_overview()
    settings = overview["settings"]
    day = overview["day"]
    health = overview["health"]
    lease = overview["lease"]
    outbox = overview["outbox"]

    print(f"Database: {settings.database_path}")
    print(f"Timezone: {settings.timezone_name}")
    print(
        f"Automation Enabled: {settings.automation_enabled} | "
        f"Transport: {settings.mail_transport} | Feature Level: {settings.feature_level}"
    )
    print(f"Gmail Auth: [{overview['gmail_auth']['code']}] {overview['gmail_auth']['message']}")

    if lease:
        print(
            f"Worker Lease: owner={lease.owner_id} token={lease.fencing_token} "
            f"expires={lease.expires_at_utc} released={lease.released_at_utc}"
        )
    else:
        print("Worker Lease: none")

    if health:
        print(
            f"Worker Health: status={health.worker_status.value} ticks={health.ticks_total} "
            f"events={health.events_processed_total} sent={health.emails_sent_total} "
            f"skipped={health.emails_skipped_total} failed={health.emails_failed_total} "
            f"last_tick={health.last_tick_finished_utc}"
        )
    else:
        print("Worker Health: no ticks recorded yet")

    if day:
        print(
            f"Today Enrolled ({day.local_date}): status={day.enrollment_status.value} "
            f"transport={day.transport_mode.value} level={day.feature_level} "
            f"cutoff_utc={day.cutoff_utc.isoformat()} frozen_at={day.frozen_at}"
        )
    else:
        print("Today Enrolled: no")

    if outbox:
        print(f"Outbox Items ({len(outbox)}):")
        for item in outbox:
            print(
                f"  - {item.mail_kind.value} [{item.state.value}] "
                f"attempts={item.attempts} due={item.due_at_utc.isoformat()} "
                f"err={item.last_error_code or '-'}"
            )
    else:
        print("Outbox Items: 0")

    for msg in overview["mismatches"]:
        print(f"WARNING: {msg}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m worker",
        description="Autonomous Phase 4 reminder worker process (APScheduler + SQLite outbox).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single bounded reconciliation/dispatch tick, release lease, and exit.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Inspect worker lease, health, enrollment, and outbox status without running a tick.",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="Optional SQLite database path override.",
    )
    args = parser.parse_args(argv)

    if args.status:
        return _print_status(args.db_path)

    settings = AutomationSettings.from_env(db_path=args.db_path)
    runtime = create_worker_runtime(settings=settings, db_path=args.db_path, init_db=True)

    if args.once:
        try:
            res = runtime.run_once()
            print(
                f"Worker tick complete: status={res.worker_status.value} "
                f"events={res.events_processed} skipped_events={res.events_skipped} "
                f"sent={res.emails_sent} skipped_mail={res.emails_skipped} "
                f"unknown={res.emails_unknown} reconciled={res.reconciled_sent} "
                f"inbound_applied={res.inbound_applied} inbound_ambiguous={res.inbound_ambiguous} "
                f"inbound_late={res.inbound_late}"
            )
            return 0 if not res.auth_required and res.events_failed == 0 else 1
        except WorkerLeaseLostError as exc:
            print(f"Worker could not acquire DB lease: {exc}", file=sys.stderr)
            return 2
        finally:
            runtime.release_lease()

    stop_event = threading.Event()
    scheduler = build_blocking_scheduler(
        runtime,
        tick_interval_seconds=settings.tick_interval_seconds,
        stop_event=stop_event,
    )

    def _handle_signal(signum, _frame) -> None:
        log_event(_LOGGER, "worker_shutdown_signal", signal=signum)
        stop_event.set()
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            pass

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    print(
        f"Starting reminder worker (transport={settings.mail_transport}, "
        f"tick={settings.tick_interval_seconds}s, db={settings.database_path}). Press Ctrl+C to stop."
    )
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        stop_event.set()
    finally:
        runtime.release_lease()
        print("Worker stopped cleanly and released DB lease.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
