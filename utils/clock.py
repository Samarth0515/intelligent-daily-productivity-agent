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


def format_utc_iso(value: datetime) -> str:
    """Format an aware datetime as fixed-precision UTC ISO text for lexicographic SQLite ordering."""
    if value.tzinfo is None:
        raise ValueError("Datetime must be timezone-aware for canonical UTC encoding.")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def parse_utc_iso(value: str | datetime) -> datetime:
    """Parse an ISO timestamp string (or datetime) into an aware UTC datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def validate_local_datetime_unambiguous(
    local_date: date,
    local_time: time,
    timezone_name: str | None = None,
) -> datetime:
    """Resolve a local date+time to an aware local datetime, rejecting DST gaps and folds."""
    tz_name = timezone_name or get_timezone_name()
    try:
        zone = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid timezone: {tz_name!r}") from exc

    naive = datetime(
        year=local_date.year,
        month=local_date.month,
        day=local_date.day,
        hour=local_time.hour,
        minute=local_time.minute,
        second=local_time.second,
    )
    dt_fold0 = naive.replace(tzinfo=zone, fold=0)
    dt_fold1 = naive.replace(tzinfo=zone, fold=1)

    utc0 = dt_fold0.astimezone(timezone.utc)
    utc1 = dt_fold1.astimezone(timezone.utc)
    roundtrip0 = utc0.astimezone(zone)

    # Nonexistent spring-forward time shifts wall clock upon UTC roundtrip
    if (
        roundtrip0.year != naive.year
        or roundtrip0.month != naive.month
        or roundtrip0.day != naive.day
        or roundtrip0.hour != naive.hour
        or roundtrip0.minute != naive.minute
    ):
        raise ValueError(
            f"Local time {local_date.isoformat()} {local_time.strftime('%H:%M')} "
            f"does not exist in timezone {tz_name!r} due to DST transition."
        )

    # Ambiguous fall-back time produces two distinct UTC instants for fold=0 and fold=1
    if utc0 != utc1:
        raise ValueError(
            f"Local time {local_date.isoformat()} {local_time.strftime('%H:%M')} "
            f"is ambiguous in timezone {tz_name!r} due to DST fallback."
        )

    return dt_fold0


def local_date_time_to_utc(
    local_date: date,
    local_time: time,
    timezone_name: str | None = None,
    *,
    reject_ambiguous_dst: bool = True,
) -> datetime:
    """Convert a local naive date+time to an aware UTC datetime."""
    if reject_ambiguous_dst:
        return validate_local_datetime_unambiguous(
            local_date, local_time, timezone_name
        ).astimezone(timezone.utc)

    tz_name = timezone_name or get_timezone_name()
    zone = ZoneInfo(tz_name)
    combined = datetime(
        year=local_date.year,
        month=local_date.month,
        day=local_date.day,
        hour=local_time.hour,
        minute=local_time.minute,
        second=local_time.second,
        tzinfo=zone,
    )
    return combined.astimezone(timezone.utc)


def day_cutoff_utc(local_date: date, timezone_name: str | None = None) -> datetime:
    """Return the exact exclusive 23:59:00 local cutoff instant in UTC."""
    return local_date_time_to_utc(
        local_date,
        time(23, 59, 0),
        timezone_name,
        reject_ambiguous_dst=True,
    )
