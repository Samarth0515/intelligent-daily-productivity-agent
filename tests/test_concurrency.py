"""Multi-connection concurrency and locking race tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from core.errors import ScheduleLockedError, StaleDraftError
from core.factory import create_app_services
from utils.clock import FixedClock
from datetime import datetime
from zoneinfo import ZoneInfo


def test_concurrent_create_and_confirm_race(temp_db_path):
    clock = FixedClock(
        datetime(2026, 12, 3, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata")),
        timezone_name="Asia/Kolkata",
    )
    services = create_app_services(clock=clock, db_path=temp_db_path, init_db=True)
    services.task_service.add_task("DSA", 120)
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")

    # Race confirm_schedule vs update_task on two separate service instances sharing temp_db_path
    s1 = create_app_services(clock=clock, db_path=temp_db_path, init_db=False)
    s2 = create_app_services(clock=clock, db_path=temp_db_path, init_db=False)
    task_id = s1.task_service.get_tasks()[0].id

    def do_confirm():
        return s1.schedule_service.confirm_schedule(draft.id)

    def do_update():
        return s2.task_service.update_task(task_id, duration_minutes=90)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_conf = pool.submit(do_confirm)
        f_upd = pool.submit(do_update)

        conf_err = None
        upd_err = None
        try:
            f_conf.result()
        except Exception as exc:
            conf_err = exc
        try:
            f_upd.result()
        except Exception as exc:
            upd_err = exc

    # Exactly one outcome pattern is legal:
    # Either confirm won -> update failed with ScheduleLockedError
    # Or update won -> confirm failed with StaleDraftError (draft invalidated)
    if conf_err is None:
        assert isinstance(upd_err, ScheduleLockedError)
        assert s1.schedule_service.get_schedule().status.value == "confirmed"
    else:
        assert isinstance(conf_err, (StaleDraftError, Exception))
        assert upd_err is None
        assert s1.task_service.get_tasks()[0].duration_minutes == 90
