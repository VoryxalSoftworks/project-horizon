"""Safety stock, reorder point and order-up-to level of item-locations (06-inventory-optimization §4).

The protection interval is the lead time plus the review period, from the start of the first period forecast. The
order-up-to level is the quantile, at the service level, of the distribution of demand over it:

- **Smooth and erratic demand, and series without a class:** a gamma with the mean and the variance of the sum. A
  period's deviation comes from its p10 to p90. A variable lead time adds (demand per day)² × its variance.
- **Intermittent and lumpy demand:** `PATHS` paths over a lead time drawn from a gamma. Each period keeps its p10, p50
  and p90, joined by lines, flat below the p10 and with an exponential tail above the p90. The length of the tail, and
  if need be a lower curve between the p50 and the p90, make its mean the point forecast (`_shape`): demand in fewer
  than one period of ten has a p90 of zero, and all of it is in the tail. The draws are the same for every item-location
  and run, so the same inputs give the same levels. A sum of more than `MAX_SERIES` series is a gamma too.

A period partly inside the interval has its share of the mean and of the variance, as if its days were independent. In
the paths, intermittent or lumpy demand comes at one moment of the period, which is inside or not.

Quantiles are never added up. What the errors of the backtest have in common, between the periods of a forecast and
between the series (customers, channels) of an item-location, sets how much of the spread cancels. It is measured over
the series of a demand class, since one series has too few origins.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
import numpy.typing as npt
from scipy.special import gammaincinv

from horizon.ml.metrics import Matrix

METHOD = "safety-stock-1"  # changes with any change to the levels this module gives
GAMMA, SIMULATION = "gamma", "simulation"
NO_FORECAST, NO_LEAD_TIME, HORIZON_TOO_SHORT = "no_forecast", "no_lead_time", "horizon_too_short"
PATHS = 10_000
MAX_SERIES = 16  # of an item-location, to simulate it: a sum of more is smooth, and each needs draws of its own
MIN_PAIRS = 200  # of errors, to measure a correlation on
_SEED = 33
_OUTLIER = 10.0  # deviations: one series the forecast missed by far does not decide for its class
_Z90 = 1.2815515655446004  # the p90 of the standard normal
_TAIL = np.log(5)  # an exponential goes from its p50 to its p90 in this many of its means

Vector = npt.NDArray[np.float64]
Indices = npt.NDArray[np.int64]
Names = npt.NDArray[np.object_]


@dataclass(frozen=True, slots=True)
class Demand:
    """The forecast of each series, (series, periods), from the first period on."""

    point: Matrix
    low: Matrix  # p10
    middle: Matrix  # p50
    high: Matrix  # p90
    group: Indices  # (series,): the item-location of each
    simulated: npt.NDArray[np.bool_]  # (series,): intermittent or lumpy
    days: Vector  # (periods,): the length of each period


@dataclass(frozen=True, slots=True)
class Terms:
    """What each item-location is computed for, in days. The service level is above 0 and below 1."""

    lead_time: Vector  # NaN when nobody said
    lead_time_deviation: Vector
    review: Vector
    service_level: Vector


@dataclass(frozen=True, slots=True)
class Correlation:
    """Of the errors, one value per item-location, 0 to 1."""

    periods: Vector  # between the periods of a series
    series: Vector  # between its series in one period
    periods_basis: Names  # each measured on its demand_class, on all, or none: taken as independent
    series_basis: Names


@dataclass(frozen=True, slots=True)
class Levels:
    """One value per item-location, NaN where `uncomputed` says why."""

    expected: Vector  # demand over the protection interval
    lead_time_demand: Vector  # expected over the lead time
    deviation: Vector  # of the demand over the protection interval
    order_up_to: Vector
    safety_stock: Vector  # order-up-to level less expected demand
    reorder_point: Vector  # demand over the lead time plus safety stock
    method: Names
    uncomputed: Names


def spread(demand: Demand) -> Matrix:
    """The deviation of each period (series, periods). A p10 cut at zero is too near the p50: the wider half counts. Of
    a series to simulate, it is the deviation of what is drawn."""
    found: Matrix = np.maximum((demand.high - demand.low) / 2, demand.high - demand.middle) / _Z90
    rows = np.flatnonzero(demand.simulated)
    if len(rows):
        low, middle, high = demand.low[rows], demand.middle[rows], demand.high[rows]
        drop, tail = _shape(demand.point[rows], low, middle, high)
        rise = high - middle - drop
        mean = 0.3 * low + 0.4 * middle + 0.3 * high - 0.2 * drop + 0.1 * tail
        square = (
            0.1 * low**2
            + 0.4 * (low**2 + low * middle + middle**2) / 3
            + 0.4 * (middle**2 + middle * rise + rise**2 / 3)
            + 0.1 * (high**2 + 2 * high * tail + 2 * tail**2)
        )
        found[rows] = np.sqrt(np.maximum(square - mean**2, 0.0))
    return found


def _shape(point: Matrix, low: Matrix, middle: Matrix, high: Matrix) -> tuple[Matrix, Matrix]:
    """How far the curve between the p50 and the p90 falls below their line at its end, and the mean of the tail above
    the p90, so that the quantiles stay and the mean is `point`. The tail starts as the exponential that goes from
    the p50 to the p90. A mean below what the quantiles allow is not reached."""
    rise = high - middle
    tail = rise / _TAIL
    gap = point - (0.3 * low + 0.4 * middle + 0.3 * high + 0.1 * tail)
    drop = np.clip(-gap / 0.2, 0.0, rise)
    left = np.maximum(-gap - 0.2 * drop, 0.0)
    return drop, np.maximum(tail + 10 * (np.maximum(gap, 0.0) - left), 0.0)


def leading(demand: Demand, groups: int) -> Indices:
    """The series with most of the demand of each item-location, whose class is the item-location's; -1 without any."""
    found = np.full(groups, -1, dtype=np.int64)
    order = np.lexsort((demand.point.sum(axis=1), demand.group))
    found[demand.group[order]] = order  # the largest of a group is written last
    return found


def correlation(
    errors: npt.NDArray[np.float64] | None, scale: Vector, group: Indices, classes: Indices, leaders: Indices
) -> Correlation:
    """From the backtest's `errors` (series, origins, lags), NaN where not scored. `scale` (series,) is what makes them
    comparable: the forecast's deviation, and not the errors' own, which with few origins would hide what they share.
    `classes` (series,) are codes from 0, and an item-location has the class of its leader (`leading`). A class with too
    few pairs takes the value of all."""
    groups = len(leaders)
    if errors is None or not errors.size:
        none = np.full(groups, "none", dtype=object)
        return Correlation(np.zeros(groups), np.zeros(groups), none, none)
    known = np.isfinite(errors) & (scale > 0)[:, None, None]
    error = np.where(known, errors, 0.0) / np.where(scale > 0, scale, 1.0)[:, None, None]
    error = np.clip(error, -_OUTLIER, _OUTLIER)

    number = int(classes.max(initial=0)) + 1
    of_group = np.where(leaders >= 0, classes[leaders], 0)
    lags = _shared(error.sum(axis=2), (error**2).sum(axis=2), known.sum(axis=2), classes, number)

    # A group of one series has no pairs, so only the others are added up.
    several = np.flatnonzero(np.bincount(group, minlength=groups) > 1)
    place = np.full(groups, -1)
    place[several] = np.arange(len(several))
    rows = np.flatnonzero(place[group] >= 0)
    shape = (len(several), *errors.shape[1:])
    total, squares, count = np.zeros(shape), np.zeros(shape), np.zeros(shape, dtype=np.int64)
    into = place[group[rows]]
    np.add.at(total, into, error[rows])
    np.add.at(squares, into, error[rows] ** 2)
    np.add.at(count, into, known[rows])
    members = _shared(total, squares, count, of_group[several], number)

    def basis(enough: npt.NDArray[np.bool_]) -> Names:
        return np.where(enough[of_group], "demand_class", "all" if enough[-1] else "none").astype(object)

    return Correlation(lags[0][of_group], members[0][of_group], basis(lags[1]), basis(members[1]))


def _shared(
    total: npt.NDArray[np.float64],
    squares: npt.NDArray[np.float64],
    count: npt.NDArray[np.int64],
    classes: Indices,
    number: int,
) -> tuple[Vector, npt.NDArray[np.bool_]]:
    """The mean product of the pairs of standardised errors over their mean square, by class, and whether the class
    had enough of them. Each has one more place, for all classes. Rows are of one class; the rest are sets of errors.
    A negative one is 0: that errors cancel more than by chance is not something to hold less stock for."""
    axes = tuple(range(1, total.ndim))
    products, pairs = (total**2 - squares).sum(axis=axes), (count * (count - 1)).sum(axis=axes)
    sums = np.zeros((4, number + 1))
    for row, values in enumerate((products, pairs, squares.sum(axis=axes), count.sum(axis=axes))):
        np.add.at(sums[row], classes, values)
    sums[:, number] = sums[:, :number].sum(axis=1)
    enough = sums[1] >= MIN_PAIRS
    square = sums[2] / np.maximum(sums[3], 1)
    found = np.where(enough, sums[0] / np.maximum(sums[1], 1) / np.where(square > 0, square, 1.0), 0.0)
    return np.clip(np.where(enough, found, found[-1]), 0.0, 1.0), enough


def levels(demand: Demand, tied: Correlation, terms: Terms) -> Levels:
    """The levels of every item-location of `terms`. One without a series in `demand` has no forecast."""
    groups, horizon = len(terms.lead_time), demand.days.sum()
    ends = np.cumsum(demand.days)
    lead = np.nan_to_num(terms.lead_time)
    interval = lead + terms.review
    there = np.bincount(demand.group, minlength=groups) > 0

    uncomputed = np.full(groups, None, dtype=object)
    uncomputed[interval > horizon] = HORIZON_TOO_SHORT
    uncomputed[np.isnan(terms.lead_time)] = NO_LEAD_TIME
    uncomputed[~there] = NO_FORECAST

    inside = _inside(interval, demand.days, ends)
    expected = _by_group((demand.point * inside[demand.group]).sum(axis=1), demand.group, groups)
    lead_time_demand = _by_group(
        (demand.point * _inside(lead, demand.days, ends)[demand.group]).sum(axis=1), demand.group, groups
    )
    daily = expected / np.where(interval > 0, interval, 1.0)
    variance = _variance(demand, inside, tied, groups) + (daily * terms.lead_time_deviation) ** 2
    deviation = np.sqrt(variance)
    order_up_to = _gamma(expected, variance, terms.service_level)

    leaders = leading(demand, groups)
    simulated = np.zeros(groups, dtype=bool)
    simulated[there] = demand.simulated[leaders[there]]
    simulated &= there & (interval <= horizon) & ~np.isnan(terms.lead_time)
    simulated &= np.bincount(demand.group, minlength=groups) <= MAX_SERIES
    width = _periods_drawn(terms, simulated, ends)
    for number, rows in _members(demand.group, simulated, tied):
        paths = _paths(demand, rows, terms, number, tied, width)
        order_up_to[number] = np.quantile(paths, terms.service_level[number], method="higher")
        deviation[number] = paths.std()
    _draws.cache_clear()  # large, and a worker lives on after the run
    _interval.cache_clear()

    out = np.array([reason is not None for reason in uncomputed], dtype=bool)
    method = np.full(groups, GAMMA, dtype=object)
    method[simulated], method[out] = SIMULATION, None
    for values in (expected, lead_time_demand, deviation, order_up_to):
        values[out] = np.nan
    safety_stock = order_up_to - expected
    reorder_point = lead_time_demand + safety_stock
    return Levels(expected, lead_time_demand, deviation, order_up_to, safety_stock, reorder_point, method, uncomputed)


def steady_levels(ahead: npt.NDArray[np.float64], days: Vector, terms: Terms) -> npt.NDArray[np.float64]:
    """The order-up-to levels that `levels` gives simulated item-locations of one series each, with a forecast that is
    the same in every period and errors that share nothing: (cells, forecasts). A cell is a row of `terms`, and `ahead`
    has the point, p10, p50 and p90 of its forecasts, (4, cells, forecasts).

    Demand in a path is then the five points of the quantile function times five sums over the periods, which depend on
    the terms alone. The sums over whole periods are added up once, for every cell."""
    point, low, middle, high = ahead
    drop, tail = _shape(point, low, middle, high)
    points = np.stack([low, middle, high, -drop, tail], axis=-1).astype(np.float32)
    ends = np.cumsum(days)
    width = _periods_drawn(terms, np.ones(len(terms.review), dtype=bool), ends)
    weights, moment = _draws(0, width, 0.0, 0.0)
    whole = np.zeros((width + 1, PATHS, 5), dtype=np.float32)  # of the periods before each
    np.cumsum(np.moveaxis(weights, 0, -1), axis=0, out=whole[1:])
    of_path, starts = whole.reshape(-1, 5), np.append(0.0, ends)  # `take` of these is ten times quicker than indexing
    path, before = np.arange(PATHS), None
    found = np.empty(point.shape)
    for cell in np.lexsort((terms.review, terms.lead_time_deviation, terms.lead_time)):
        times = tuple(float(one[cell]) for one in (terms.lead_time, terms.lead_time_deviation, terms.review))
        if times != before:  # cells with the same times share the sums
            lead, deviation, review = before = times
            drawn = _lead_times(lead, deviation) if deviation > 0 and lead > 0 else np.full(PATHS, lead)
            interval = drawn + review
            full = np.searchsorted(ends[:width], interval, side="right")  # periods inside to the end
            last = np.minimum(full, width - 1)
            share = ((interval - starts[last]) / days[last]).astype(np.float32)
            partly = (full < width) & (moment.take(last * PATHS + path) < share)
            beyond = np.maximum(interval - ends[-1], 0.0) / ends[-1]  # as in `_interval`
            sums = of_path.take((full + partly) * PATHS + path, axis=0)
            sums += whole[width] * beyond[:, None].astype(np.float32)
        paths = points[cell] @ sums.T
        rank = int(np.ceil(terms.service_level[cell] * (PATHS - 1)))  # np.quantile's "higher", at half its time
        found[cell] = np.partition(paths, rank, axis=1)[:, rank]
    _draws.cache_clear()  # as `levels` does
    return found


def _inside(length: Vector, days: Vector, ends: Vector) -> Matrix:
    """The share of each period in the first `length` days: (len(length), periods)."""
    share: Matrix = np.clip((length[:, None] - (ends - days)) / days, 0.0, 1.0)
    return share


def _by_group(values: Vector, group: Indices, groups: int) -> Vector:
    return np.bincount(group, weights=values, minlength=groups).astype(np.float64)


def _variance(demand: Demand, inside: Matrix, tied: Correlation, groups: int) -> Vector:
    """Of each item-location's demand in the shares `inside` of the periods. The variance of a period grows with its
    share, and what it has in common with another period with both shares. Two series in two periods share the product
    of both correlations."""
    whole, share = spread(demand), inside[demand.group]
    part = whole * share

    def total(values: Matrix) -> Matrix:
        found = np.zeros((groups, values.shape[1]))
        np.add.at(found, demand.group, values)
        return found

    squares = total(part**2)
    across_periods = _by_group(part.sum(axis=1) ** 2, demand.group, groups) - squares.sum(axis=1)
    across_series = inside * (total(whole) ** 2 - total(whole**2))
    by_period = total(part)
    across_both = by_period.sum(axis=1) ** 2 - (by_period**2).sum(axis=1) - across_periods
    variance: Vector = (
        total(whole**2 * share).sum(axis=1)
        + tied.periods * across_periods
        + tied.series * across_series.sum(axis=1)
        + tied.periods * tied.series * across_both
    )
    return np.maximum(variance, 0.0)


def _gamma(mean: Vector, variance: Vector, level: Vector) -> Vector:
    """The quantile of a gamma with this mean and variance; the mean where nothing varies."""
    varies = (mean > 0) & (variance > 0)
    shape = np.where(varies, mean**2 / np.where(varies, variance, 1.0), 1.0)
    return np.where(varies, gammaincinv(shape, level) * mean / shape, np.maximum(mean, 0.0))


def _members(group: Indices, wanted: npt.NDArray[np.bool_], tied: Correlation) -> Iterator[tuple[int, Indices]]:
    """Each wanted item-location and the rows of its series, those with the same correlations together: they share
    their draws."""
    order = np.argsort(group, kind="stable")
    starts = np.searchsorted(group[order], np.arange(len(wanted) + 1))
    numbers = np.flatnonzero(wanted)
    for number in numbers[np.lexsort((tied.series[numbers], tied.periods[numbers]))]:
        yield int(number), order[starts[number] : starts[number + 1]]


def _periods_drawn(terms: Terms, simulated: npt.NDArray[np.bool_], ends: Vector) -> int:
    """The periods that the longest interval of any simulated item-location reaches: one width for the draws of all."""
    lead, deviation = terms.lead_time[simulated], terms.lead_time_deviation[simulated]
    varies = (lead > 0) & (deviation > 0)
    shape = (np.where(varies, lead, 1.0) / np.where(varies, deviation, 1.0)) ** 2
    longest = np.where(varies, gammaincinv(shape, (PATHS - 0.5) / PATHS) * lead / shape, lead) + terms.review[simulated]
    return min(int(np.searchsorted(ends, longest.max(initial=0.0))) + 1, len(ends))


def _paths(demand: Demand, rows: Indices, terms: Terms, number: int, tied: Correlation, width: int) -> Vector:
    """Demand over the protection interval in each path, from draws of `width` periods."""
    share, beyond = _interval(
        float(terms.lead_time[number]),
        float(terms.lead_time_deviation[number]),
        float(terms.review[number]),
        tuple(demand.days.tolist()),
    )
    used = len(share)
    periods, series = round(float(tied.periods[number]), 2), round(float(tied.series[number]), 2)
    total = np.zeros(PATHS)
    for slot, row in enumerate(rows):
        low, middle, high = demand.low[row, :used], demand.middle[row, :used], demand.high[row, :used]
        drop, tail = _shape(demand.point[row, :used], low, middle, high)
        weights, moment = _draws(slot, width, periods, series)
        drawn = np.einsum(
            "kt,ktn->tn", np.stack([low, middle, high, -drop, tail]).astype(np.float32), weights[:, :used]
        )
        counted = moment[:used] < share if demand.simulated[row] else share  # a steady customer sells every day
        total += np.einsum("tn,tn->n", drawn, np.broadcast_to(counted + beyond, drawn.shape))
    return total


@lru_cache(maxsize=64)
def _interval(
    lead: float, deviation: float, review: float, days: tuple[float, ...]
) -> tuple[npt.NDArray[np.float32], npt.NDArray[np.float32]]:
    """The share of each period inside the interval, (periods, paths), up to the last with any, and what each period
    counts for besides: demand past the horizon goes on at the horizon's average. One path when nothing varies."""
    length, ends = np.array(days), np.cumsum(days)
    interval = (_lead_times(lead, deviation) if deviation > 0 and lead > 0 else np.array([lead])) + review
    share = _inside(interval, length, ends)
    used = max(int(np.count_nonzero(share.any(axis=0))), 1)  # those with a share come first
    beyond = np.maximum(interval - ends[-1], 0.0) / ends[-1]
    return np.ascontiguousarray(share.T[:used], dtype=np.float32), beyond.astype(np.float32)


def _even(drawn: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    """The rank of each path as a level, 0 to 1. Every item-location has the same draws, so what chance does to one
    period would be an error in all of them: ranks leave none, and keep which paths are high together."""
    order = np.argsort(np.argsort(drawn, axis=-1), axis=-1)
    return np.asarray((order + 0.5) / PATHS, dtype=np.float64)


def _lead_times(mean: float, deviation: float) -> Vector:
    """A lead time for each path, in days: a gamma, so that none is negative. Its quantile function is slow, so it is
    worked out at some of the ranks, all of the outer ones among them, and joined by lines."""
    rank, some = _lead_time_ranks()
    shape = (mean / deviation) ** 2
    days = gammaincinv(shape, (some + 0.5) / PATHS) * mean / shape
    return np.asarray(np.interp(rank, some, days), dtype=np.float64)


@lru_cache(maxsize=1)
def _lead_time_ranks() -> tuple[Indices, Indices]:
    """The rank of each path's lead time, and those to work the gamma out at."""
    rank = np.argsort(np.random.default_rng([_SEED, 0]).random(size=PATHS))
    return rank, np.unique(np.concatenate([np.arange(200), np.arange(0, PATHS, 25), np.arange(PATHS - 200, PATHS)]))


@lru_cache(maxsize=2 * MAX_SERIES)
def _draws(
    slot: int, count: int, periods: float, series: float
) -> tuple[npt.NDArray[np.float32], npt.NDArray[np.float32]]:
    """The draws of the first `count` periods for the item-location's series `slot`, in each path: how much of its p10,
    p50, p90, drop and tail (`_shape`) its demand is, (5, periods, paths), and the moment of the period it comes at,
    0 to 1. A quantile function made of lines is a weighted sum of its points, so one draw serves every item-location.
    The normals behind it have the two correlations, and the moments of two series that of the series, so that what they
    share is not lost in a period partly inside. The draws of a period do not depend on `count`."""
    common = np.random.default_rng([_SEED, 1])
    everything, same_period = common.normal(size=PATHS), common.normal(size=(count, PATHS))
    own = np.random.default_rng([_SEED, 2, slot])
    same_series, rest = own.normal(size=PATHS), own.normal(size=(count, PATHS))
    normal = (
        np.sqrt(series * periods) * everything
        + np.sqrt(series * (1 - periods)) * same_period
        + np.sqrt((1 - series) * periods) * same_series
        + np.sqrt((1 - series) * (1 - periods)) * rest
    )
    level = _even(normal)
    first, second = np.clip((level - 0.1) / 0.4, 0.0, 1.0), np.clip((level - 0.5) / 0.4, 0.0, 1.0)  # along each line
    tail = np.where(level > 0.9, np.log(0.1 / (1 - level)), 0.0)  # an exponential of mean 1
    weights = np.stack([1 - first, first - second, second, np.where(level < 0.9, second, 0.0), tail])
    together = np.random.default_rng([_SEED, 3]).normal(size=(count, PATHS))
    alone = np.random.default_rng([_SEED, 4, slot]).normal(size=(count, PATHS))
    moment = _even(np.sqrt(series) * together + np.sqrt(1 - series) * alone)
    return weights.astype(np.float32), moment.astype(np.float32)
