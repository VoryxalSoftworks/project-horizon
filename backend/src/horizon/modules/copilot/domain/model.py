"""The semantic model and what may be asked of it (issue #135, ADR-0013, 07-ai-copilot §2.2). Pure."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from urllib.parse import quote

from horizon.core.permissions import Permission
from horizon.modules.copilot.domain.errors import InvalidMetricQuery

FIRST_DAY, LAST_DAY = date(1970, 1, 1), date(2149, 6, 6)  # that the store can hold
MAX_DAYS = 1830  # of a query's period: five years
MAX_ENCODED = 30_000  # characters of the filters' codes in the request to the store, as in the planning grid


class Source(StrEnum):
    """Where numbers come from. The metrics of a query are all of one, so that a row never mixes two sets of rows."""

    FORECAST = "forecast"  # of a run
    DEMAND = "demand"  # the snapshot that the run was made from
    STOCK = "stock"  # the newest balances
    PLAN = "plan"  # a plan version, with the forecast it was built on


class Unit(StrEnum):
    ITEM_UNITS = "item_units"  # each item in its own unit of measure
    CURRENCY = "currency"  # the tenant's


class Bucket(StrEnum):
    """The length of a period, the shortest first."""

    DAY = "day"
    WEEK = "week"
    MONTH = "month"
    QUARTER = "quarter"


PERIOD = "period_start"
DEMAND_TYPE = "demand_type"
MEMBERS: Mapping[str, str] = {  # the hierarchy whose first level a code is of
    "item_code": "product",
    "location_code": "location",
    "customer_code": "customer",
    "channel_code": "channel",
}
# The levels above the members, by the names their dimensions have as columns. A tenant's own words for them differ
# between tenants and between versions of a tree; a number does not.
LEVELS: Mapping[str, tuple[str, int]] = {
    f"{hierarchy}_level_{level}": (hierarchy, level) for hierarchy in MEMBERS.values() for level in range(2, 9)
}
_SERIES = frozenset({*MEMBERS, DEMAND_TYPE, PERIOD})
# The columns a definition may add up, and those it may group and filter by. The names are those of the projections.
MEASURES: Mapping[Source, frozenset[str]] = {
    Source.FORECAST: frozenset({"forecast"}),
    Source.DEMAND: frozenset({"quantity", "value"}),
    Source.STOCK: frozenset({"on_hand", "in_transit", "on_order"}),
    Source.PLAN: frozenset({"consensus", "statistical"}),
}
KEYS: Mapping[Source, frozenset[str]] = {
    Source.FORECAST: _SERIES,
    Source.DEMAND: _SERIES,
    Source.STOCK: frozenset({"item_code", "location_code"}),
    Source.PLAN: _SERIES | LEVELS.keys(),
}


@dataclass(frozen=True, slots=True)
class Metric:
    """The sum of a column of a source."""

    name: str
    source: Source
    column: str
    unit: Unit
    permission: Permission


@dataclass(frozen=True, slots=True)
class Dimension:
    name: str
    column: str


@dataclass(frozen=True, slots=True)
class SemanticModel:
    """One version. In a released one a name keeps its meaning (packages/semantic-model/README.md)."""

    version: int
    metrics: Mapping[str, Metric]
    dimensions: Mapping[str, Dimension]


type SemanticModels = Mapping[int, SemanticModel]


@dataclass(frozen=True, slots=True)
class CodeFilter:
    dimension: str
    codes: tuple[str, ...]  # any of them


@dataclass(frozen=True, slots=True)
class MetricQuery:
    version: int
    metrics: tuple[str, ...]
    dimensions: tuple[str, ...] = ()
    filters: tuple[CodeFilter, ...] = ()
    first: date | None = None  # only the periods that start on this day or later
    last: date | None = None  # and on this day or before
    bucket: Bucket | None = None  # None: the data's own periods
    order_by: str | None = None  # a metric, the largest first; None: by the dimensions
    limit: int = 100


@dataclass(frozen=True, slots=True)
class Chosen:
    """A query with its names looked up. What the store is asked is made from this alone, never from a name."""

    source: Source
    metrics: tuple[Metric, ...]
    dimensions: tuple[Dimension, ...]
    filters: tuple[tuple[Dimension, tuple[str, ...]], ...]
    first: date | None
    last: date | None
    bucket: Bucket | None
    order_by: int | None  # a place in `metrics`
    limit: int

    @property
    def permissions(self) -> frozenset[Permission]:
        return frozenset(metric.permission for metric in self.metrics)


def choose(models: SemanticModels, query: MetricQuery) -> Chosen:
    """Look up the names of the query. Raises `InvalidMetricQuery`."""
    model = models.get(query.version)
    if model is None:
        raise InvalidMetricQuery(f"no such version of the semantic model; there is {_names(map(str, models))}")
    metrics = tuple(_found(model.metrics, name, "metric") for name in _once(query.metrics, "metric"))
    if not metrics:
        raise InvalidMetricQuery("name a metric")
    source = metrics[0].source
    if any(metric.source is not source for metric in metrics):
        raise InvalidMetricQuery("the metrics come from several sources: ask for those of each in a query of its own")
    dimensions = tuple(_dimension(model, source, name) for name in _once(query.dimensions, "dimension"))
    _once([one.dimension for one in query.filters], "filter")
    filters = tuple((_dimension(model, source, one.dimension), one.codes) for one in query.filters)
    if any(dimension.column == PERIOD for dimension, _ in filters):
        raise InvalidMetricQuery("choose periods with `first` and `last`, not with a filter")
    if sum(len(quote(code, safe="")) + 9 for _, codes in filters for code in codes) > MAX_ENCODED:
        raise InvalidMetricQuery("the filters name too many codes")
    _check_period(query, source, by_period=any(dimension.column == PERIOD for dimension in dimensions))
    if query.order_by is not None and query.order_by not in query.metrics:
        raise InvalidMetricQuery("order by one of the query's metrics")
    order_by = None if query.order_by is None else query.metrics.index(query.order_by)
    return Chosen(source, metrics, dimensions, filters, query.first, query.last, query.bucket, order_by, query.limit)


def check_series(chosen: Chosen, keys: Set[str], own: Bucket) -> None:
    """Whether data with these keys and periods can answer. Raises `InvalidMetricQuery`."""
    asked = (*chosen.dimensions, *(dimension for dimension, _ in chosen.filters))
    if missing := sorted({one.name for one in asked if one.column != PERIOD and one.column not in keys}):
        raise InvalidMetricQuery(f"the run's series have no {_names(missing)}")
    if DEMAND_TYPE in keys and not (
        any(one.column == DEMAND_TYPE for one in chosen.dimensions)
        or any(one.column == DEMAND_TYPE and len(set(codes)) == 1 for one, codes in chosen.filters)
    ):
        raise InvalidMetricQuery("the series have demand types, which never add up: group by them or filter by one")
    order = list(Bucket)
    if chosen.bucket is not None and order.index(chosen.bucket) < order.index(own):
        raise InvalidMetricQuery(f"the data is by {own.value}: it has no {chosen.bucket.value}s")


def _check_period(query: MetricQuery, source: Source, *, by_period: bool) -> None:
    first, last = query.first, query.last
    if source is Source.STOCK and (first or last or query.bucket):
        raise InvalidMetricQuery("stock is of the day of the newest balances: it has no periods")
    if query.bucket is not None and not by_period:
        raise InvalidMetricQuery("a bucket needs the dimension of the periods")
    if source is Source.DEMAND and (first is None or last is None):
        raise InvalidMetricQuery("demand needs both `first` and `last`")
    if any(day is not None and not FIRST_DAY <= day <= LAST_DAY for day in (first, last)):
        raise InvalidMetricQuery(f"days go from {FIRST_DAY} to {LAST_DAY}")
    if first is not None and last is not None and not 0 <= (last - first).days <= MAX_DAYS:
        raise InvalidMetricQuery(f"`last` is not before `first`, and at most {MAX_DAYS} days after it")


def _dimension(model: SemanticModel, source: Source, name: str) -> Dimension:
    found = _found(model.dimensions, name, "dimension")
    if found.column not in KEYS[source]:
        raise InvalidMetricQuery(f"{source.value} metrics have no dimension {found.name}")
    return found


def _found[T](known: Mapping[str, T], name: str, what: str) -> T:
    if name not in known:  # what was sent is not repeated
        raise InvalidMetricQuery(f"no such {what} in this version; there is {_names(known)}")
    return known[name]


def _once(names: tuple[str, ...] | list[str], what: str) -> tuple[str, ...]:
    if len(set(names)) != len(names):
        raise InvalidMetricQuery(f"name each {what} once")
    return tuple(names)


def _names(names: Iterable[str]) -> str:
    return ", ".join(sorted(names))
