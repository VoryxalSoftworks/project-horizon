"""Safety stock, reorder point and order-up-to level of item-locations (06-inventory-optimization §4).

The protection interval is the lead time plus the review period, from the start of the first period forecast. The
order-up-to level is the quantile, at the service level, of the distribution of demand over it:

- **Smooth and erratic demand, and series without a class:** a gamma with the mean and the variance of the sum. A
  period's deviation comes from its p10 to p90. A variable lead time adds (demand per day)² × its variance.
- **Intermittent and lumpy demand:** `PATHS` paths drawn from each period's quantiles, joined by lines, flat below the
  p10 and with an exponential tail above the p90, over a lead time drawn from a gamma. The draws are the same for every
  item-location and run, so the same inputs give the same levels.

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
from scipy.special import gammaincinv, ndtr

from horizon.ml.metrics import Matrix

METHOD = "safety-stock-1"  # changes with any change to the levels this module gives
GAMMA, SIMULATION = "gamma", "simulation"
NO_FORECAST, NO_LEAD_TIME, HORIZON_TOO_SHORT = "no_forecast", "no_lead_time", "horizon_too_short"
PATHS = 10_000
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
    basis: Names  # measured on its demand_class, on all, or none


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
    """The deviation of each period (series, periods). A p10 cut at zero is too near the p50: the wider half counts."""
    found: Matrix = np.maximum((demand.high - demand.low) / 2, demand.high - demand.middle) / _Z90
    return found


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
    basis = np.full(groups, "none", dtype=object)
    if errors is None or not errors.size:
        return Correlation(np.zeros(groups), np.zeros(groups), basis)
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

    (periods, enough), (between, _) = lags, members
    basis[:] = np.where(enough[of_group], "demand_class", "all" if enough[-1] else "none")
    return Correlation(periods[of_group], between[of_group], basis)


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
    for number, rows in _members(demand.group, simulated):
        paths = _paths(demand, rows, terms, number, tied)
        order_up_to[number] = np.quantile(paths, terms.service_level[number])
        deviation[number] = paths.std()

    out = np.array([reason is not None for reason in uncomputed], dtype=bool)
    method = np.full(groups, GAMMA, dtype=object)
    method[simulated], method[out] = SIMULATION, None
    for values in (expected, lead_time_demand, deviation, order_up_to):
        values[out] = np.nan
    safety_stock = order_up_to - expected
    reorder_point = lead_time_demand + safety_stock
    return Levels(expected, lead_time_demand, deviation, order_up_to, safety_stock, reorder_point, method, uncomputed)


def _inside(length: Vector, days: Vector, ends: Vector) -> Matrix:
    """The share of each period in the first `length` days: (len(length), periods)."""
    share: Matrix = np.clip((length[:, None] - (ends - days)) / days, 0.0, 1.0)
    return share


def _by_group(values: Vector, group: Indices, groups: int) -> Vector:
    return np.bincount(group, weights=values, minlength=groups).astype(np.float64)


def _variance(demand: Demand, inside: Matrix, tied: Correlation, groups: int) -> Vector:
    """Of each item-location's demand in the shares `inside` of the periods. Two series in two periods share the
    product of both correlations."""
    part = spread(demand) * inside[demand.group]
    by_period = np.zeros((groups, part.shape[1]))
    np.add.at(by_period, demand.group, part)
    alone = _by_group((part**2).sum(axis=1), demand.group, groups)
    by_series = _by_group(part.sum(axis=1) ** 2, demand.group, groups)
    periods, series = tied.periods, tied.series
    variance: Vector = (
        (1 - series) * (1 - periods) * alone
        + (1 - series) * periods * by_series
        + series * (1 - periods) * (by_period**2).sum(axis=1)
        + series * periods * by_period.sum(axis=1) ** 2
    )
    return variance


def _gamma(mean: Vector, variance: Vector, level: Vector) -> Vector:
    """The quantile of a gamma with this mean and variance; the mean where nothing varies."""
    varies = (mean > 0) & (variance > 0)
    shape = np.where(varies, mean**2 / np.where(varies, variance, 1.0), 1.0)
    return np.where(varies, gammaincinv(shape, level) * mean / shape, np.maximum(mean, 0.0))


def _members(group: Indices, wanted: npt.NDArray[np.bool_]) -> Iterator[tuple[int, Indices]]:
    """Each wanted item-location and the rows of its series."""
    order = np.argsort(group, kind="stable")
    starts = np.searchsorted(group[order], np.arange(len(wanted) + 1))
    for number in np.flatnonzero(wanted):
        yield int(number), order[starts[number] : starts[number + 1]]


def _paths(demand: Demand, rows: Indices, terms: Terms, number: int, tied: Correlation) -> Vector:
    """Demand over the protection interval in each path."""
    weight = _weights(
        float(terms.lead_time[number]),
        float(terms.lead_time_deviation[number]),
        float(terms.review[number]),
        tuple(demand.days.tolist()),
    )
    used, horizon = len(weight), demand.point.shape[1]
    periods, series = round(float(tied.periods[number]), 2), round(float(tied.series[number]), 2)
    total = np.zeros(PATHS)
    for slot, row in enumerate(rows):
        quantiles = np.stack([demand.low[row, :used], demand.middle[row, :used], demand.high[row, :used]])
        draws = _draws(slot, horizon, periods, series)[:, :used]
        if weight.shape[1] == 1:  # the same interval in every path: one product
            total += np.einsum("kt,ktn->n", (quantiles * weight[:, 0]).astype(np.float32), draws)
        else:
            total += np.einsum("tn,tn->n", np.einsum("kt,ktn->tn", quantiles.astype(np.float32), draws), weight)
    return total


@lru_cache(maxsize=64)
def _weights(lead: float, deviation: float, review: float, days: tuple[float, ...]) -> npt.NDArray[np.float32]:
    """(periods, paths): the share of each period inside the interval, up to the last with any. One path when the lead
    time does not vary. Demand past the horizon goes on at the horizon's average."""
    length, ends = np.array(days), np.cumsum(days)
    interval = (_lead_times(lead, deviation) if deviation > 0 and lead > 0 else np.array([lead])) + review
    share = _inside(interval, length, ends) + (np.maximum(interval - ends[-1], 0.0) / ends[-1])[:, None]
    used = max(int(np.count_nonzero(share.any(axis=0))), 1)  # those with a share come first
    return np.ascontiguousarray(share.T[:used], dtype=np.float32)


def _lead_times(mean: float, deviation: float) -> Vector:
    """A lead time for each path, in days: a gamma, so that none is negative."""
    uniform = ndtr(np.random.default_rng([_SEED, 0]).normal(size=PATHS))
    shape = (mean / deviation) ** 2
    return np.asarray(gammaincinv(shape, uniform) * mean / shape, dtype=np.float64)


@lru_cache(maxsize=16)
def _draws(slot: int, horizon: int, periods: float, series: float) -> npt.NDArray[np.float32]:
    """(3, horizon, paths): how much of its p10, p50 and p90 the demand of the item-location's series `slot` is, in
    each path and period. A quantile function made of lines is a weighted sum of its points, so one draw serves every
    item-location. The normals behind it have the two correlations."""
    common = np.random.default_rng([_SEED, 1])
    everything, same_period = common.normal(size=(PATHS, 1)), common.normal(size=(PATHS, horizon))
    own = np.random.default_rng([_SEED, 2, slot])
    same_series, rest = own.normal(size=(PATHS, 1)), own.normal(size=(PATHS, horizon))
    normal = (
        np.sqrt(series * periods) * everything
        + np.sqrt(series * (1 - periods)) * same_period
        + np.sqrt((1 - series) * periods) * same_series
        + np.sqrt((1 - series) * (1 - periods)) * rest
    )
    level = ndtr(normal)
    tail = np.log(0.1 / np.maximum(1 - level, 1e-12)) / _TAIL  # of p90 - p50, above the p90
    low = np.where(level < 0.1, 1.0, np.where(level < 0.5, (0.5 - level) / 0.4, 0.0))
    middle = np.select(
        [level < 0.1, level < 0.5, level < 0.9], [0.0, (level - 0.1) / 0.4, (0.9 - level) / 0.4], default=-tail
    )
    high = np.select([level < 0.5, level < 0.9], [0.0, (level - 0.5) / 0.4], default=1 + tail)
    return np.stack([low.T, middle.T, high.T]).astype(np.float32)
