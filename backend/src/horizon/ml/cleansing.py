"""Corrections to the training target: outliers and stockouts (04-forecasting-engine §4).

The recorded demand is never changed. Every correction is a record with its reason, and the target is the
recorded demand with the corrections applied, so leaving one out undoes it.

The expected demand of a period is a running median plus, from two seasons of history on, the median of the same
season of every year. Medians ignore the outliers they are used to find. Everything is computed on the square
root of demand: the spread of demand grows with its size, and on the plain scale the ordinary peaks of an
erratic series would be cut, about a tenth of its volume.

A panel ends at its as-of date, so corrections computed from it cannot have seen a later period.

A peak that a known event explains (`Panel.explained`: a holiday, a commercial date, a promotion or campaign) is
kept, not capped: it is recorded with the reason `event` and its recorded quantity, so the results name it and
the target does not change (#231). Low outliers are capped whatever the calendar says, and `respect_events`
turns it off.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from horizon.core.canonical.contracts import Bucket
from horizon.ml.classification import ERRATIC, INTERMITTENT, LUMPY, SMOOTH, Classification
from horizon.ml.metrics import Matrix
from horizon.ml.panel import CENSORED, OBSERVED, SEASON_LENGTH, Panel, blocks

METHOD = "median-sqrt-3"  # changes with any change to the numbers this module gives
OUTLIER, STOCKOUT, EVENT = 0, 1, 2
REASONS = ("outlier", "stockout", "event")  # by code
MIN_DEMAND_PERIODS = 8  # fewer periods with demand have no reliable spread: no outliers are looked for
# The least spread of a period, as a share of its expected root. Without it a series that never varies would have
# every other value cut. With k = 4 nothing between 25 % and 225 % of the expected demand is an outlier.
MIN_SPREAD = 0.125
# This many periods with demand in a row beyond the limit, on one side, are a new level and not outliers. Next to
# the as-of date medians cannot follow a new level yet, and the latest demand matters most to a forecast.
LEVEL_RUN = 3
# The first trend of a seasonal series is read only where its window holds this share of the most periods it holds
# anywhere in the series. A window with a long gap has part of a season, and its median leans to that part.
WHOLE_SEASON = 0.9
_MAD_TO_SIGMA = 1.4826

Mask = npt.NDArray[np.bool_]


@dataclass(frozen=True, slots=True)
class _Season:
    length: int  # periods
    trend: int  # running median window when a season is estimated too
    level: int  # running median window alone; shorter, since it must follow the season


_SEASONS: dict[Bucket, _Season] = {
    "day": _Season(SEASON_LENGTH["day"], 29, 29),
    "week": _Season(SEASON_LENGTH["week"], 27, 13),
    "month": _Season(SEASON_LENGTH["month"], 7, 5),
}


@dataclass(frozen=True, slots=True)
class CleansingSettings:
    outliers: bool = True
    outlier_k: float = 4.0  # robust standard deviations
    stockouts: bool = True
    respect_events: bool = True  # keep the peaks a known event explains

    def __post_init__(self) -> None:
        if not 0 < self.outlier_k < float("inf"):
            raise ValueError(f"k must be a positive number, got {self.outlier_k}")


@dataclass(frozen=True, slots=True)
class Corrections:
    """One entry per corrected period, by series and then period. `limit` is NaN for a stockout. An `EVENT` entry is
    a kept peak: its corrected quantity is the recorded one."""

    series: npt.NDArray[np.int64]
    period: npt.NDArray[np.int64]
    reason: npt.NDArray[np.int8]
    recorded: npt.NDArray[np.float64]  # NaN when a stockout's quantity was not recorded
    corrected: npt.NDArray[np.float64]
    expected: npt.NDArray[np.float64]
    limit: npt.NDArray[np.float64]

    def __len__(self) -> int:
        return len(self.series)

    def where(self, keep: Mask) -> Corrections:
        return Corrections(*(getattr(self, name)[keep] for name in self.__slots__))


def cleanse(panel: Panel, classes: Classification, settings: CleansingSettings | None = None) -> Corrections:
    chosen = settings or CleansingSettings()
    parts = [_cleanse(panel, classes, chosen, block) for block in blocks(panel)]
    return Corrections(*(np.concatenate([getattr(part, name) for part in parts]) for name in Corrections.__slots__))


def training_target(panel: Panel, corrections: Corrections) -> Matrix:
    """The recorded demand with `corrections` applied; pass fewer of them to undo the others. A stockout without
    a correction keeps what was recorded."""
    target = panel.quantity.copy()
    target[corrections.series, corrections.period] = corrections.corrected
    return target


def expected_demand(panel: Panel, classes: Classification, settings: CleansingSettings | None = None) -> Matrix:
    """The demand that every period would normally have: what a stockout is filled with (§4.1, step 5). NaN for
    a series without a class."""
    chosen = settings or CleansingSettings()
    return np.concatenate([_fit(panel, classes, chosen, block).estimate for block in blocks(panel)])


@dataclass(frozen=True, slots=True)
class _Fit:
    """For a block of series: what the recorded demand says each period would normally be."""

    outlier: Mask
    kept: Mask  # peaks a known event explains: beyond the limit, and left as recorded
    limit: Matrix  # the capped value of a period beyond either limit
    typical: Matrix  # the square of the expected root
    estimate: Matrix  # `typical`, scaled so that over the observed periods it adds up to the demand


def _cleanse(panel: Panel, classes: Classification, settings: CleansingSettings, block: slice) -> Corrections:
    quantity, state = panel.quantity[block], panel.state[block]
    fit = _fit(panel, classes, settings, block)
    outlier, kept, limit = fit.outlier, fit.kept, fit.limit
    typical, estimate = fit.typical, fit.estimate
    stockout = np.zeros_like(outlier)
    if settings.stockouts:  # never below what was sold
        sold = np.where(np.isfinite(quantity), quantity, 0.0)
        stockout = (state == CENSORED) & np.isfinite(estimate) & (estimate > sold)

    series, period = np.nonzero(outlier | stockout | kept)
    filled = stockout[series, period]
    explained = kept[series, period]
    return Corrections(
        series=series + block.start,
        period=period,
        reason=np.where(filled, STOCKOUT, np.where(explained, EVENT, OUTLIER)).astype(np.int8),
        recorded=quantity[series, period],
        corrected=np.where(
            filled, estimate[series, period], np.where(explained, quantity[series, period], limit[series, period])
        ),
        expected=np.where(filled, estimate[series, period], typical[series, period]),
        limit=np.where(filled, np.nan, limit[series, period]),
    )


def _fit(panel: Panel, classes: Classification, settings: CleansingSettings, block: slice) -> _Fit:
    quantity, state, code = panel.quantity[block], panel.state[block], classes.code[block]
    observed = (state == OBSERVED) & np.isfinite(quantity)
    demand = observed & (quantity > 0)
    root = np.sqrt(np.where(observed, np.maximum(quantity, 0.0), np.nan))
    regular = (code == SMOOTH) | (code == ERRATIC)
    sparse = (code == INTERMITTENT) | (code == LUMPY)

    # A sparse series is compared with its own demand, since most of its periods have none.
    expected = np.repeat(_median(np.where(demand, root, np.nan))[:, None], root.shape[1], axis=1)
    expected[regular] = _seasonal_level(root[regular], _SEASONS[panel.bucket])

    residual = np.where(demand, root - expected, np.nan)
    spread = np.maximum(_MAD_TO_SIGMA * _median(np.abs(residual))[:, None], MIN_SPREAD * expected)
    low = np.maximum(expected - settings.outlier_k * spread, 0.0)
    high = expected + settings.outlier_k * spread
    outlier = np.zeros_like(demand)
    kept = np.zeros_like(demand)
    if settings.outliers:
        checked = (regular | sparse) & (demand.sum(axis=1) >= MIN_DEMAND_PERIODS)
        peak = checked[:, None] & _isolated(root, high, demand)
        dip = checked[:, None] & _isolated(-root, -low, demand)
        if settings.respect_events and panel.explained is not None:
            kept = peak & panel.explained[block]
        outlier = (peak & ~kept) | dip
    limit = np.where(root > expected, high, low) ** 2
    target = np.where(outlier, limit, np.where(observed, quantity, np.nan))

    # The square of a median root is below the mean, and a sparse series has periods without demand. Scale the
    # expected demand so that over the observed periods it adds up to the demand.
    typical = expected**2
    fitted = np.where(observed & np.isfinite(typical), typical, 0.0).sum(axis=1)
    actual = np.where(observed, np.maximum(target, 0.0), 0.0).sum(axis=1)
    ratio = np.divide(actual, fitted, out=np.zeros_like(actual), where=fitted > 0)
    return _Fit(outlier, kept, limit, typical, typical * ratio[:, None])


def _isolated(root: Matrix, limit: Matrix, demand: Mask) -> Mask:
    """The periods with demand beyond `limit` that are not among `LEVEL_RUN` in a row beyond it. Periods without
    demand are skipped. The whole run is held against the one limit: the medians follow a new level within it."""
    series, period = np.nonzero(demand)
    beyond = np.zeros((2 * LEVEL_RUN - 1, len(series)), dtype=bool)  # by distance, -2 to 2
    for row, distance in enumerate(range(1 - LEVEL_RUN, LEVEL_RUN)):
        here = slice(max(-distance, 0), max(len(series) - max(distance, 0), 0))
        there = slice(max(distance, 0), max(len(series) + min(distance, 0), 0))
        values = root[series[there], period[there]]
        beyond[row, here] = (values > limit[series[here], period[here]]) & (series[there] == series[here])
    in_run = np.zeros(len(series), dtype=bool)
    for first in range(LEVEL_RUN):
        in_run |= beyond[first : first + LEVEL_RUN].all(axis=0)
    isolated = np.zeros_like(demand)
    isolated[series, period] = beyond[LEVEL_RUN - 1] & ~in_run
    return isolated


def _seasonal_level(values: Matrix, season: _Season) -> Matrix:
    """The expected value of every period: a running median, plus a season for series with two or more of them."""
    level = _running_median(values, season.level)
    periods = values.shape[1]
    known = np.isfinite(values)
    span = periods - np.argmax(known, axis=1) - np.argmax(known[:, ::-1], axis=1)
    long = known.any(axis=1) & (span >= 2 * season.length)
    if not long.any():
        return level
    values = values[long]
    seasons = -(-periods // season.length)
    # A window shorter than a season would leave part of the season in the trend, and a gap is filled from the trend
    # next to it: the leftover would be spread over the whole gap (#362).
    whole = max(season.trend, season.length // 2 * 2 + 1)
    padded = np.full((len(values), seasons * season.length), np.nan)
    padded[:, :periods] = values - _running_median(values, whole, share=WHOLE_SEASON)
    years = padded.reshape(len(values), seasons, season.length)
    # The same period of every year and its neighbours: a year is not a whole number of weeks.
    pooled = np.concatenate([np.roll(years, shift, axis=2) for shift in (-1, 0, 1)], axis=1)
    profile = np.nan_to_num(_median(pooled.transpose(0, 2, 1)))
    profile -= _median(profile)[:, None]
    seasonal = np.tile(profile, (1, seasons))[:, :periods]
    # Without the season a shorter window is safe, and it follows a change of level sooner.
    level[long] = np.maximum(_running_median(values - seasonal, season.trend) + seasonal, 0.0)
    return level


def _running_median(values: Matrix, window: int, share: float = 0.0) -> Matrix:
    """The centred running median. Where a window has too few values, as in a long stockout, it is on a line
    between the medians around the gap, or at the nearest one when the gap is at an end. `share` also asks for that
    part of the most values a window of the series has."""
    count, periods = values.shape
    half = window // 2
    padded = np.pad(values, ((0, 0), (half, half)), constant_values=np.nan)
    windows = np.lib.stride_tricks.sliding_window_view(padded, window, axis=1)
    level = _median(windows)
    # A median of one or two values would follow an outlier next to a gap, and the gap would be filled with it.
    held = np.isfinite(windows).sum(axis=2)
    known = held >= np.maximum(max(half // 2 + 1, 3), share * held.max(axis=1, keepdims=True))
    if known.all():
        return level
    never = ~known.any(axis=1)  # too few values, too far apart: one level for the series
    level[never], known[never] = _median(values[never])[:, None], True

    at = np.arange(periods)
    before = np.maximum.accumulate(np.where(known, at, -1), axis=1)
    after = np.minimum.accumulate(np.where(known, at, periods)[:, ::-1], axis=1)[:, ::-1]
    before, after = np.where(before < 0, after, before), np.where(after == periods, before, after)
    rows = np.arange(count)[:, None]
    weight = (at - before) / np.maximum(after - before, 1)
    return np.asarray(np.where(known, level, level[rows, before] * (1 - weight) + level[rows, after] * weight))


def _median(values: Matrix) -> Matrix:
    """The median of the last axis without its NaNs; NaN if it has nothing else. Vectorised, which `np.nanmedian`
    is not when there are NaNs."""
    ordered = np.sort(values, axis=-1)  # NaNs last
    count = np.isfinite(ordered).sum(axis=-1)
    lower = np.maximum(count - 1, 0) // 2
    upper = np.minimum(count // 2, values.shape[-1] - 1)
    low = np.take_along_axis(ordered, lower[..., None], axis=-1)[..., 0]
    high = np.take_along_axis(ordered, upper[..., None], axis=-1)[..., 0]
    return np.asarray(np.where(count > 0, (low + high) / 2, np.nan))
