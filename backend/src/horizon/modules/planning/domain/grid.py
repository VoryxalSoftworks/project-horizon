"""What the planning grid may be asked, and its columns (issue #414, 09-api-design §4). Pure.

Rows are levels of the plan's hierarchies, one inside the other: `rows` names them in order and `parents` the codes of
the rows that are open, so an answer has the rows of one level only. Level 1 of a hierarchy is its members (items,
locations, customers, channels); the levels above are its nodes. `OUTSIDE` stands for the series that are under no
node of the hierarchy version, so that the rows of every level add up to the same total.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from urllib.parse import quote

from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.errors import InvalidGridQuery

OUTSIDE = ""  # no code is empty
MAX_COLUMNS = 104
# Codes travel to ClickHouse in the address of the request, which has room for 65,536 characters once encoded. Quoting
# can double what is counted here.
MAX_ENCODED = 30_000


class Hierarchy(StrEnum):
    PRODUCT = "product"
    LOCATION = "location"
    CUSTOMER = "customer"
    CHANNEL = "channel"


class Bucket(StrEnum):
    """The length of a period, the shortest first."""

    DAY = "day"
    WEEK = "week"
    MONTH = "month"
    QUARTER = "quarter"


@dataclass(frozen=True, slots=True)
class Level:
    hierarchy: Hierarchy
    level: int


@dataclass(frozen=True, slots=True)
class Filter:
    at: Level
    codes: tuple[str, ...]  # any of them; `OUTSIDE` alone for the series under no node


@dataclass(frozen=True, slots=True)
class GridQuery:
    rows: tuple[Level, ...]
    parents: tuple[str, ...]  # a code for each of the first levels of `rows`: the answer has the next level's rows
    filters: tuple[Filter, ...]
    bucket: Bucket | None  # None: the forecast's own periods
    first: date | None
    last: date | None
    demand_type: DemandType | None = None  # None: that of the run, when it has one or none

    def __post_init__(self) -> None:
        if not self.rows or len(self.parents) >= len(self.rows):
            raise InvalidGridQuery("name one more level of rows than there are open parents")
        for place, one in enumerate(self.rows):
            if any(other.hierarchy is one.hierarchy and other.level <= one.level for other in self.rows[:place]):
                raise InvalidGridQuery("the levels of one hierarchy go down, each one once")
        if sum(len(quote(code, safe="")) + 9 for one in self.conditions for code in one.codes) > MAX_ENCODED:
            raise InvalidGridQuery("the filters name too many codes: ask for nodes higher up")

    @property
    def shown(self) -> Level:
        """The level of the answer's rows."""
        return self.rows[len(self.parents)]

    @property
    def conditions(self) -> tuple[Filter, ...]:
        """The filters, with the open rows."""
        opened = zip(self.rows, self.parents, strict=False)
        return (*self.filters, *(Filter(level, (code,)) for level, code in opened))

    def check_levels(self, counts: Mapping[Hierarchy, int]) -> None:
        check_levels((*self.rows, *(each.at for each in self.filters)), counts)


def check_levels(levels: Iterable[Level], counts: Mapping[Hierarchy, int]) -> None:
    """Whether the plan has every level asked for. `counts`: the levels of each hierarchy version it has. Level 1
    needs none: every series names its members."""
    for one in levels:
        if one.level > max(1, counts.get(one.hierarchy, 1)):
            raise InvalidGridQuery(f"the plan's {one.hierarchy.value} hierarchy has no level {one.level}")


@dataclass(frozen=True, slots=True)
class Columns:
    """The answer's periods, and which of the forecast's own periods each one adds up."""

    starts: tuple[date, ...]
    skipped: int  # the forecast's periods before the first one shown
    parts: tuple[tuple[int, ...], ...]  # positions in what follows them

    @property
    def length(self) -> int:
        """How many of the forecast's own periods are shown."""
        return sum(len(places) for places in self.parts)

    def of(self, values: Sequence[float]) -> list[float]:
        return [sum(values[place] for place in places) for places in self.parts]


def columns(query: GridQuery, first: date, periods: int, own: Bucket) -> Columns:
    """The columns of a forecast of `periods` periods of the length `own`, from `first` on. A week belongs to the month
    and the quarter it starts in, so the first and the last column may hold part of one."""
    found = periods_shown(query.bucket, query.first, query.last, first, periods, own)
    if len(found.starts) > MAX_COLUMNS:
        raise InvalidGridQuery(f"an answer has at most {MAX_COLUMNS} periods: ask for a longer one or for fewer")
    return found


def periods_shown(
    asked: Bucket | None, since: date | None, until: date | None, first: date, periods: int, own: Bucket
) -> Columns:
    """The periods of the length `asked` that start from `since` to `until`, of a forecast as in `columns`."""
    bucket = asked or own
    order = list(Bucket)
    if order.index(bucket) < order.index(own):
        raise InvalidGridQuery(f"the forecast is by {own.value}: it has no {bucket.value}s")
    found: dict[date, list[int]] = {}
    skipped = 0
    for place in range(periods):
        start = step(first, place, own)
        if (since is None or start >= since) and (until is None or start <= until):
            found.setdefault(start if bucket is own else _start_of(start, bucket), []).append(place - skipped)
        elif not found:
            skipped += 1
    return Columns(tuple(found), skipped, tuple(tuple(places) for places in found.values()))


def step(first: date, places: int, own: Bucket) -> date:
    if own is Bucket.MONTH:
        months = first.year * 12 + first.month - 1 + places
        return date(months // 12, months % 12 + 1, 1)
    return first + timedelta(days=places * (7 if own is Bucket.WEEK else 1))


def _start_of(day: date, bucket: Bucket) -> date:
    if bucket is Bucket.WEEK:
        return day - timedelta(days=day.weekday())
    month = day.month if bucket is Bucket.MONTH else (day.month - 1) // 3 * 3 + 1
    return date(day.year, month, 1)


def has_ranges(query: GridQuery, own: Bucket) -> bool:
    """Whether the columns of a forecast by `own` are weeks: nothing else has a measured range (04 §9)."""
    return own is Bucket.WEEK and query.bucket in (None, Bucket.WEEK)


@dataclass(frozen=True, slots=True)
class GridRow:
    code: str  # OUTSIDE for the series under no node
    name: str | None
    series: int
    values: tuple[float, ...]  # by column: the forecast
    consensus: tuple[float, ...]  # the same with the plan's edits


@dataclass(frozen=True, slots=True)
class GridPage:
    demand_type: DemandType | None  # of every number; None: the run's series have none
    periods: tuple[date, ...]
    rows: tuple[GridRow, ...]
    next_cursor: str | None
    seq: int  # the edits up to it are in `consensus`
    pending: bool  # whether there are later ones, still to be applied


class NoRanges(StrEnum):
    """Why an answer has no ranges at all. Neither is an error: the numbers of the same request are right."""

    WEEKS_ONLY = "weeks_only"
    RUN_WITHOUT_ERRORS = "run_without_errors"  # made before #401, or with the choice rule before #28


@dataclass(frozen=True, slots=True)
class RangeRow:
    code: str
    series: int
    measured_series: int  # those with an error in the backtest; the others only add to the forecast
    low: tuple[float, ...] | None  # by column; None: too few errors
    high: tuple[float, ...] | None


@dataclass(frozen=True, slots=True)
class RangePage:
    demand_type: DemandType | None
    unavailable: NoRanges | None
    periods: tuple[date, ...] = ()
    measured_periods: int = 0  # the first ones of `periods`, as far ahead as the backtest went
    rows: tuple[RangeRow, ...] = ()
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class LockRow:
    """The locked series of a row, by column."""

    code: str
    locked: tuple[int, ...]  # with every period of the column locked
    partly: tuple[int, ...]  # with some of them


@dataclass(frozen=True, slots=True)
class LockPage:
    demand_type: DemandType | None
    periods: tuple[date, ...]
    rows: tuple[LockRow, ...]  # those with a locked series only
    seq: int  # the locks and unlocks up to it are in
