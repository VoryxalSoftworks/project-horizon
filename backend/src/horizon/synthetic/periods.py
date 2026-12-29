"""Time buckets and the Brazilian calendar effects the generator applies to them."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np
import numpy.typing as npt

from horizon.synthetic.profiles import Bucket

# History ends just before this date unless `until` names another. It is fixed so the output never depends on the clock.
ANCHOR = date(2026, 11, 30)  # a Monday
WEEKS_PER_YEAR = 52
MONTHS_PER_YEAR = 12


@dataclass(frozen=True, slots=True)
class Calendar:
    """Per-period features shared by every series. Arrays have one entry per period."""

    starts: tuple[date, ...]
    holiday_days: npt.NDArray[np.int64]  # national holidays on a weekday inside the period
    working_days: npt.NDArray[np.int64]  # weekdays inside the period
    black_friday: npt.NDArray[np.bool_]
    year_end: npt.NDArray[np.bool_]  # 1 to 24 December, the retail peak
    year_fraction: npt.NDArray[np.float64]  # mid-period position in the year, 0 to 1


def easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month, day = divmod(h + ell - 7 * m + 114, 31)
    return date(year, month, day + 1)


def national_holidays(year: int) -> frozenset[date]:
    """Brazilian national holidays, including the Easter-based ones and Carnival."""
    sunday = easter(year)
    fixed = [(1, 1), (4, 21), (5, 1), (9, 7), (10, 12), (11, 2), (11, 15), (12, 25)]
    if year >= 2024:
        fixed.append((11, 20))  # Consciência Negra, national since 2024
    movable = [
        sunday - timedelta(days=48),
        sunday - timedelta(days=47),
        sunday - timedelta(days=2),
        sunday + timedelta(days=60),
    ]  # Carnival Monday and Tuesday, Good Friday, Corpus Christi
    return frozenset([date(year, month, day) for month, day in fixed] + movable)


def black_friday(year: int) -> date:
    """The day after the fourth Thursday of November (US Thanksgiving), as retail in Brazil follows it."""
    first = date(year, 11, 1)
    first_thursday = first + timedelta(days=(3 - first.weekday()) % 7)
    return first_thursday + timedelta(weeks=3, days=1)


def period_starts(bucket: Bucket, years: int, until: date = ANCHOR) -> tuple[date, ...]:
    """Start date of every period, oldest first, ending just before `until`, a Monday."""
    if bucket == "week":
        count = years * WEEKS_PER_YEAR
        return tuple(until - timedelta(weeks=count - k) for k in range(count))
    count = years * MONTHS_PER_YEAR
    last = until.year * 12 + until.month - 1  # the month that contains `until`, excluded
    return tuple(_month(last - count + k) for k in range(count))


def _month(index: int) -> date:
    year, month0 = divmod(index, 12)
    return date(year, month0 + 1, 1)


def build_calendar(bucket: Bucket, years: int, until: date = ANCHOR) -> Calendar:
    starts = period_starts(bucket, years, until)
    ends = (*starts[1:], until if bucket == "week" else _month(starts[-1].year * 12 + starts[-1].month))
    holidays: set[date] = set()
    for year in range(starts[0].year, ends[-1].year + 1):
        holidays |= national_holidays(year)
    fridays = {black_friday(year) for year in range(starts[0].year, ends[-1].year + 1)}

    holiday_days, working_days, is_black_friday, is_year_end, year_fraction = [], [], [], [], []
    for start, end in zip(starts, ends, strict=True):
        days = [start + timedelta(days=n) for n in range((end - start).days)]
        weekdays = [day for day in days if day.weekday() < 5]
        working_days.append(len(weekdays))
        holiday_days.append(sum(day in holidays for day in weekdays))
        is_black_friday.append(any(day in fridays for day in days))
        is_year_end.append(any(day.month == 12 and day.day <= 24 for day in days))
        middle = start + (end - start) / 2
        year_fraction.append((middle.timetuple().tm_yday - 1) / 365.25)
    return Calendar(
        starts=starts,
        holiday_days=np.array(holiday_days, dtype=np.int64),
        working_days=np.array(working_days, dtype=np.int64),
        black_friday=np.array(is_black_friday, dtype=np.bool_),
        year_end=np.array(is_year_end, dtype=np.bool_),
        year_fraction=np.array(year_fraction, dtype=np.float64),
    )
