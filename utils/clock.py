"""Timezone-aware clock abstraction for deterministic local dates and UTC audit times."""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import get_timezone_name


class Clock(Protocol):
    """Protocol for injectable application clocks."""

    @property
    def timezone_name(self) -> str: ...

    def now_utc(self) -> datetime: ...

    def now_local(self) -> datetime: ...

    def today(self) -> date: ...

    def local_time(self) -> time: ...


class SystemClock:
    """Real system clock pinned to the configured IANA timezone."""

    def __init__(self, timezone_name: str | None = None):
        tz_name = timezone_name or get_timezone_name()
        try:
            self._zone = ZoneInfo(tz_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid timezone: {tz_name!r}") from exc
        self._timezone_name = tz_name

    @property
    def timezone_name(self) -> str:
        return self._timezone_name

    def now_utc(self) -> datetime:
        return datetime.now(timezone.utc)

    def now_local(self) -> datetime:
        return datetime.now(self._zone)

    def today(self) -> date:
        return self.now_local().date()

    def local_time(self) -> time:
        local_dt = self.now_local()
        return time(hour=local_dt.hour, minute=local_dt.minute)


class FixedClock:
    """Deterministic clock for tests and evaluations."""

    def __init__(self, current_local: datetime, timezone_name: str = "Asia/Kolkata"):
        try:
            self._zone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid timezone: {timezone_name!r}") from exc
        self._timezone_name = timezone_name
        if current_local.tzinfo is None:
            self._local_dt = current_local.replace(tzinfo=self._zone)
        else:
            self._local_dt = current_local.astimezone(self._zone)

    @property
    def timezone_name(self) -> str:
        return self._timezone_name

    def advance_to(self, new_local: datetime) -> None:
        if new_local.tzinfo is None:
            self._local_dt = new_local.replace(tzinfo=self._zone)
        else:
            self._local_dt = new_local.astimezone(self._zone)

    def now_utc(self) -> datetime:
        return self._local_dt.astimezone(timezone.utc)

    def now_local(self) -> datetime:
        return self._local_dt

    def today(self) -> date:
        return self._local_dt.date()

    def local_time(self) -> time:
        return time(hour=self._local_dt.hour, minute=self._local_dt.minute)


def local_date_time_to_utc(
    local_date: date,
    local_time: time,
    timezone_name: str | None = None,
) -> datetime:
    """Convert a local naive minute-precision date+time to an aware UTC datetime."""
    tz_name = timezone_name or get_timezone_name()
    zone = ZoneInfo(tz_name)
    combined = datetime(
        year=local_date.year,
        month=local_date.month,
        day=local_date.day,
        hour=local_time.hour,
        minute=local_time.minute,
        tzinfo=zone,
    )
    return combined.astimezone(timezone.utc)
