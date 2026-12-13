"""When a schedule is due (ADR-0020): daily, or weekly on a weekday, at a local time in an IANA time zone. Pure: no
I/O, so a module's domain can hold one.

`next_after` is the first due time strictly after an instant, so a scheduler that was down for weeks starts a
schedule once, not once per missed period.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

type Every = Literal["daily", "weekly"]
EVERY: tuple[Every, ...] = ("daily", "weekly")


@dataclass(frozen=True, slots=True)
class Recurrence:
    """When a schedule is due: daily, or weekly on `weekday` (0 is Monday), at `at` in `time_zone`."""

    every: Every
    at: time
    time_zone: str
    weekday: int | None = None

    def __post_init__(self) -> None:
        if self.every not in EVERY:
            raise ValueError(f"every is one of {EVERY}")
        if (self.every == "weekly") != (self.weekday is not None):
            raise ValueError("a weekly schedule has a weekday, a daily one has none")
        if self.weekday is not None and not 0 <= self.weekday <= 6:
            raise ValueError("weekday is 0 (Monday) to 6 (Sunday)")
        if self.at.tzinfo is not None:
            raise ValueError("the time is a local time, in the schedule's time zone")
        try:
            ZoneInfo(self.time_zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("time_zone is an IANA time zone, such as America/Sao_Paulo") from None

    def next_after(self, instant: datetime) -> datetime:
        """The first due time strictly after `instant` (aware), in UTC. A local time that a clock change skips
        (02:30 on a spring-forward night) is due one hour later by the wall clock; one that a clock change repeats
        is due once, at its first occurrence."""
        zone = ZoneInfo(self.time_zone)
        start = instant.astimezone(zone).date()
        for offset in range(9):
            day = start + timedelta(days=offset)
            if self.weekday is not None and day.weekday() != self.weekday:
                continue
            due = datetime.combine(day, self.at, tzinfo=zone).astimezone(UTC)
            if due > instant:
                return due
        raise AssertionError("a daily or weekly schedule is due within 8 days")  # pragma: no cover

    def local_date(self, instant: datetime) -> date:
        """The date of `instant` in the schedule's time zone."""
        return instant.astimezone(ZoneInfo(self.time_zone)).date()
