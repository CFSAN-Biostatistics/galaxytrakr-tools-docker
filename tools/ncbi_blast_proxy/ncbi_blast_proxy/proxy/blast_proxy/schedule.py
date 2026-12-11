"""When the proxy may spend a Blast.cgi search.

NCBI asks for runs of more than 50 searches to happen on weekends or between
9 pm and 5 am US Eastern on weekdays, and moves anyone above ~100 searches per
24 h to a slower queue. The proxy turns that into two rolling-24 h budgets:

* ``daily_search_cap`` for all Put attempts, and
* ``peak_search_cap`` for those made during weekday peak hours.

Time-shifting does not raise the daily ceiling; it moves the bulk of the work
to where NCBI says it belongs and keeps peak-hour capacity for small jobs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

DAY = 86400.0


def is_peak(now: float, tz: str, start_hour: int, end_hour: int) -> bool:
    local = datetime.fromtimestamp(now, ZoneInfo(tz))
    return local.weekday() < 5 and start_hour <= local.hour < end_hour


def next_offpeak_start(now: float, tz: str, start_hour: int, end_hour: int) -> float:
    """The next moment that is off-peak (now, if it already is)."""
    if not is_peak(now, tz, start_hour, end_hour):
        return now
    local = datetime.fromtimestamp(now, ZoneInfo(tz))
    boundary = local.replace(hour=end_hour % 24, minute=0, second=0, microsecond=0)
    if end_hour == 24:
        boundary += timedelta(days=1)
    return boundary.astimezone(timezone.utc).timestamp()


@dataclass(frozen=True)
class Budget:
    peak: bool
    daily_used: int
    daily_cap: int
    peak_used: int
    peak_cap: int

    @property
    def remaining(self) -> int:
        left = self.daily_cap - self.daily_used
        if self.peak:
            left = min(left, self.peak_cap - self.peak_used)
        return max(0, left)


def current_budget(store, settings, now: float) -> Budget:
    since = now - DAY
    return Budget(
        peak=is_peak(now, settings.timezone, settings.peak_start_hour, settings.peak_end_hour),
        daily_used=store.searches_since(since),
        daily_cap=settings.daily_search_cap,
        peak_used=store.searches_since(since, peak_only=True),
        peak_cap=settings.peak_search_cap,
    )
