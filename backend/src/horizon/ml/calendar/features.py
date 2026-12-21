"""Calendar features per location and period, the same for a run's backtest and its forecast (04 §5.1; #98).

One row per location and period: the days of the period, its working days, its holidays by kind, the commercial
dates in it and the weeks to and from them, and the days of the tenant's events by kind, in the period and in the
periods just before and after (leads and lags). Locations that share a place and the same events share their
values, so the work grows with the distinct places, and the table with locations × periods.

Only events known when the run was made count: recorded before then and not deleted before then. Holidays and commercial
dates follow fixed rules, so they are known for the horizon too.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime

import numpy as np
import numpy.typing as npt
import pyarrow as pa

from horizon.core.canonical.contracts import BUCKETS, Bucket
from horizon.ml.calendar import (
    COMMERCIAL_DATES,
    FIRST_YEAR,
    KINDS,
    LAST_YEAR,
    Place,
    commercial_dates,
    holidays,
    shared_place,
)

EVENT_KINDS = ("holiday", "promotion", "campaign", "closure", "other")
MAX_WEEKS = 8  # weeks to and from a commercial date are capped here: further away, it no longer matters
_WORKDAY_OFF = ("national", "state", "municipal")  # optional days are left to the models


@dataclass(frozen=True, slots=True)
class Event:
    """A tenant's event, as a run sees it. `location_codes` empty: every location."""

    kind: str
    starts_on: date
    ends_on: date  # inclusive
    recorded_at: datetime
    deleted_at: datetime | None = None
    location_codes: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if self.kind not in EVENT_KINDS:
            raise ValueError(f"an event's kind is one of {EVENT_KINDS}")
        if self.ends_on < self.starts_on:
            raise ValueError("an event ends on or after its first day")

    def known_by(self, moment: datetime) -> bool:
        """Recorded before `moment`, and not deleted before it."""
        return self.recorded_at < moment and (self.deleted_at is None or self.deleted_at >= moment)


def feature_names() -> tuple[str, ...]:
    """The feature columns, in table order, after `location_code` and `period`."""
    return (
        "days_in_period",
        "working_days",
        *(f"holidays_{kind}" for kind in KINDS),
        *(f"{name}_{part}" for name in COMMERCIAL_DATES for part in ("in_period", "weeks_to", "weeks_from")),
        *(f"event_days_{kind}{when}" for kind in EVENT_KINDS for when in ("", "_next", "_previous")),
    )


def calendar_features(
    periods: npt.NDArray[np.datetime64],
    bucket: Bucket,
    places: Mapping[str | None, Place],
    events: Iterable[Event],
    *,
    known_by: datetime,
) -> pa.Table:
    """Features of every location of `places` for every period of `periods` (first days, oldest first), in
    location then period order. Only events recorded before `known_by` and not deleted before it count.

    A `None` location stands for series without one: it has national holidays and the events of every location."""
    if bucket not in BUCKETS:
        raise ValueError(f"bucket is one of {BUCKETS}")
    starts = np.asarray(periods, dtype="datetime64[D]")
    if starts.size == 0 or not places:
        return _empty()
    bounds = _bounds(starts, bucket)  # one period before and one after, for leads and lags
    days = np.arange(bounds[0], bounds[-1], dtype="datetime64[D]")
    first_year, last_year = (_year(days[0]), _year(days[-1]))
    if first_year < FIRST_YEAR or last_year > LAST_YEAR:
        raise ValueError(f"periods run from {FIRST_YEAR} to {LAST_YEAR}")
    period_of = np.searchsorted(bounds, days, side="right") - 1  # 0 is the period before the first
    known = [event for event in events if event.known_by(known_by)]
    everywhere = tuple(i for i, event in enumerate(known) if not event.location_codes)
    scoped: dict[str, list[int]] = {}  # location -> the events that name it: one pass over the events
    for i, event in enumerate(known):
        for code in event.location_codes:
            scoped.setdefault(code, []).append(i)

    locations = sorted(places, key=lambda code: (code is None, code or ""))
    keys: dict[tuple[Place, tuple[int, ...]], int] = {}
    group_of = np.empty(len(locations), dtype=np.int64)
    for row, location in enumerate(locations):
        own = tuple(scoped.get(location, ())) if location is not None else ()
        key = (shared_place(places[location]), own)
        group_of[row] = keys.setdefault(key, len(keys))
    common = _commercial(bounds, first_year, last_year)
    by_group = [
        _group(days, period_of, len(bounds) - 1, place, [known[i] for i in (*everywhere, *own)]) for place, own in keys
    ]
    return _rows(locations, starts, group_of, by_group, common)


def _group(
    days: npt.NDArray[np.datetime64],
    period_of: npt.NDArray[np.intp],
    count: int,
    place: Place,
    events: Sequence[Event],
) -> dict[str, npt.NDArray[np.int16]]:
    """Features of one place and set of events, for the periods with one before and one after."""

    def per_period(mask: npt.NDArray[np.bool_]) -> npt.NDArray[np.int16]:
        return np.bincount(period_of, weights=mask, minlength=count).astype(np.int16)

    kind_of = np.full(days.size, -1, dtype=np.int8)
    first = days[0]
    for holiday in holidays(place, _year(days[0]), _year(days[-1])):
        at = int((np.datetime64(holiday.day, "D") - first).astype(int))
        if 0 <= at < days.size:
            kind_of[at] = KINDS.index(holiday.kind)
    weekday = (days.astype("datetime64[D]").astype(np.int64) + 3) % 7  # 1970-01-01 was a Thursday: Monday is 0
    off = np.isin(kind_of, [KINDS.index(kind) for kind in _WORKDAY_OFF])
    values = {
        "days_in_period": per_period(np.ones(days.size, dtype=bool)),
        "working_days": per_period((weekday < 5) & ~off),
        **{f"holidays_{kind}": per_period(kind_of == KINDS.index(kind)) for kind in KINDS},
    }
    of_kind: dict[str, list[Event]] = {kind: [] for kind in EVENT_KINDS}
    for event in events:
        of_kind[event.kind].append(event)
    for kind in EVENT_KINDS:
        covered = np.zeros(days.size, dtype=bool)
        for event in of_kind[kind]:
            start = int((np.datetime64(event.starts_on, "D") - first).astype(int))
            end = int((np.datetime64(event.ends_on, "D") - first).astype(int)) + 1
            covered[max(start, 0) : max(min(end, days.size), 0)] = True
        in_period = per_period(covered)
        values[f"event_days_{kind}"] = in_period
        values[f"event_days_{kind}_next"] = np.append(in_period[1:], 0).astype(np.int16)
        values[f"event_days_{kind}_previous"] = np.insert(in_period[:-1], 0, 0).astype(np.int16)
    return values


def _commercial(
    bounds: npt.NDArray[np.datetime64], first_year: int, last_year: int
) -> dict[str, npt.NDArray[np.int16]]:
    """Commercial date features, the same for every location, for the periods with one before and one after."""
    starts, ends = bounds[:-1], bounds[1:]
    values: dict[str, npt.NDArray[np.int16]] = {}
    for name in COMMERCIAL_DATES:
        years = (max(first_year - 1, FIRST_YEAR), min(last_year + 1, LAST_YEAR))
        dates = np.array(commercial_dates(name, *years), dtype="datetime64[D]")
        inside = np.searchsorted(dates, ends, side="left") - np.searchsorted(dates, starts, side="left")
        following = np.searchsorted(dates, ends, side="left")  # the first date on or after the period's end
        preceding = np.searchsorted(dates, starts, side="left") - 1  # the last date before the period's start
        after = (dates[np.minimum(following, dates.size - 1)] - ends).astype(int) // 7
        before = (starts - np.timedelta64(1, "D") - dates[np.maximum(preceding, 0)]).astype(int) // 7
        to = np.where(following < dates.size, after, MAX_WEEKS)
        since = np.where(preceding >= 0, before, MAX_WEEKS)
        values[f"{name}_in_period"] = inside.astype(np.int16)
        values[f"{name}_weeks_to"] = np.minimum(to, MAX_WEEKS).astype(np.int16)
        values[f"{name}_weeks_from"] = np.minimum(since, MAX_WEEKS).astype(np.int16)
    return values


def _rows(
    locations: Sequence[str | None],
    starts: npt.NDArray[np.datetime64],
    group_of: npt.NDArray[np.int64],
    by_group: Sequence[Mapping[str, npt.NDArray[np.int16]]],
    common: Mapping[str, npt.NDArray[np.int16]],
) -> pa.Table:
    """One row per location and period, in that order. Group values cover the period before and after too, which
    are dropped; the table is built once, column by column, without a sort."""
    count = starts.size
    inside = slice(1, count + 1)
    columns: dict[str, pa.Array[pa.Scalar[pa.DataType]]] = {
        "location_code": pa.array(np.repeat(np.array(locations, dtype=object), count), pa.string()),
        "period": pa.array(np.tile(starts, len(locations)), pa.date32()),
    }
    for name in feature_names():
        if name in common:
            values = np.tile(common[name][inside], len(locations))
        else:
            stacked = np.stack([group[name][inside] for group in by_group])  # (groups, periods)
            values = stacked[group_of].ravel()
        columns[name] = pa.array(values, pa.int16())
    return pa.table(columns)


def _empty() -> pa.Table:
    types: dict[str, pa.DataType] = {"location_code": pa.string(), "period": pa.date32()}
    types.update(dict.fromkeys(feature_names(), pa.int16()))
    return pa.schema(types).empty_table()


def _bounds(starts: npt.NDArray[np.datetime64], bucket: Bucket) -> npt.NDArray[np.datetime64]:
    """First days of the period before, of every period, of the period after, and the end of that one."""
    steps = np.arange(-1, starts.size + 2)
    first = starts[0]
    if bucket == "day":
        found = first + steps.astype("timedelta64[D]")
    elif bucket == "week":
        found = first + (7 * steps).astype("timedelta64[D]")
    else:
        found = (first.astype("datetime64[M]") + steps.astype("timedelta64[M]")).astype("datetime64[D]")
    return np.asarray(found, dtype="datetime64[D]")


def _year(day: np.datetime64) -> int:
    return int(str(np.datetime64(day, "Y")))
