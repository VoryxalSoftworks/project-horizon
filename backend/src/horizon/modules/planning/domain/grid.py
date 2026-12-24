"""What the planning grid may be asked, and its columns (issue #414, 09-api-design §4). Pure.

Rows are levels of the plan's hierarchies, one inside the other: `rows` names them in order and `parents` the codes of
the rows that are open, so an answer has the rows of one level only. Level 1 of a hierarchy is its members (items,
locations, customers, channels); the levels above are its nodes. `OUTSIDE` stands for the series that are under no
node of the hierarchy version, so that the rows of every level add up to the same total.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

from horizon.modules.planning.domain.errors import InvalidGridQuery

OUTSIDE = ""  # no code is empty
MAX_COLUMNS = 104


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

    def __post_init__(self) -> None:
        if not self.rows or len(self.parents) >= len(self.rows):
            raise InvalidGridQuery("name one more level of rows than there are open parents")
        for place, one in enumerate(self.rows):
            if any(other.hierarchy is one.hierarchy and other.level <= one.level for other in self.rows[:place]):
                raise InvalidGridQuery("the levels of one hierarchy go down, each one once")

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
        """Whether the plan has every level asked for. `counts`: the levels of each hierarchy version it has. Level 1
        needs none: every series names its members."""
        for one in (*self.rows, *(each.at for each in self.filters)):
            if one.level > max(1, counts.get(one.hierarchy, 1)):
                raise InvalidGridQuery(f"the plan's {one.hierarchy.value} hierarchy has no level {one.level}")


@dataclass(frozen=True, slots=True)
class Columns:
    """The answer's periods, and which of the forecast's own periods each one adds up."""

    starts: tuple[date, ...]
    parts: tuple[tuple[int, ...], ...]  # positions in the array of the forecast's own periods

    def of(self, values: Sequence[float]) -> list[float]:
        return [sum(values[place] for place in places) for places in self.parts]


def columns(query: GridQuery, first: date, periods: int, own: Bucket) -> Columns:
    """The columns of a forecast of `periods` periods of the length `own`, from `first` on. A week belongs to the month
    and the quarter it starts in, so the first and the last column may hold part of one."""
    bucket = query.bucket or own
    order = list(Bucket)
    if order.index(bucket) < order.index(own):
        raise InvalidGridQuery(f"the forecast is by {own.value}: it has no {bucket.value}s")
    found: dict[date, list[int]] = {}
    for place in range(periods):
        start = _step(first, place, own)
        if (query.first is None or start >= query.first) and (query.last is None or start <= query.last):
            found.setdefault(start if bucket is own else _start_of(start, bucket), []).append(place)
    if len(found) > MAX_COLUMNS:
        raise InvalidGridQuery(f"an answer has at most {MAX_COLUMNS} periods: ask for a longer one or for fewer")
    return Columns(tuple(found), tuple(tuple(places) for places in found.values()))


def _step(first: date, places: int, own: Bucket) -> date:
    if own is Bucket.MONTH:
        months = first.year * 12 + first.month - 1 + places
        return date(months // 12, months % 12 + 1, 1)
    return first + timedelta(days=places * (7 if own is Bucket.WEEK else 1))


def _start_of(day: date, bucket: Bucket) -> date:
    if bucket is Bucket.WEEK:
        return day - timedelta(days=day.weekday())
    month = day.month if bucket is Bucket.MONTH else (day.month - 1) // 3 * 3 + 1
    return date(day.year, month, 1)


@dataclass(frozen=True, slots=True)
class GridRow:
    code: str  # OUTSIDE for the series under no node
    name: str | None
    series: int
    values: tuple[float, ...]  # by column


@dataclass(frozen=True, slots=True)
class GridPage:
    periods: tuple[date, ...]
    rows: tuple[GridRow, ...]
    next_cursor: str | None
