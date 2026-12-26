"""The models a series is forecast with: the best few of its backtest, averaged (04-forecasting-engine §7, ADR-0008).

From the rolling origins alone, at the decision lag:

1. A model with a larger absolute error than seasonal naive is out. Seasonal naive stays alone where nothing beats it.
2. The `TOP` best of the others are averaged, weighted by the inverse of their error. One with more than `LIMIT` times
   the error of the best is left out: where a single model knows what drives a series, such as its promotions, the
   others only blur it.
3. A series scored in less than `MIN_SHARE` of the periods says too little about itself: it takes the choice of its
   demand class and value class, made the same way from the value-weighted errors of the group. A group of fewer than
   `MIN_SERIES` series takes the choice of the demand class, and that one, if it is small too, the choice of all series.

Ties go to the order of the models, so the same errors give the same choice.

A run that is compared with an earlier one changes the models of a series only when the new ones are better by a margin
(`keeps`), and a series can have its model pinned (`pin_of`) (#402).

The interval of the average is calibrated on its own residuals (`horizon.ml.calibration`). The residuals of an origin
come from weights learned without that origin (`weights_without`): an average judged by the errors that chose it looks
better than it is, and its interval would be too narrow.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

import numpy as np
import numpy.typing as npt
import pyarrow as pa

from horizon.ml.backtest import (
    BENCHMARK,
    BacktestSettings,
    Indices,
    Origin,
    RollingErrors,
    Scopes,
    rolling_errors,
)
from horizon.ml.metrics import Matrix
from horizon.ml.panel import Panel

METHOD = "top-inverse-error-1"  # changes with any change to the numbers this module gives
TOP = 3
LIMIT = 2.0
MIN_SHARE = 0.5
MIN_SERIES = 30

Weigh = Callable[[RollingErrors], Matrix]  # (series, model): the weight of each model, 1 in all for every series


def choose_top_k(errors: RollingErrors) -> Matrix:
    """The weight of each model for each series: the rule of this module."""
    benchmark = errors.models.index(BENCHMARK)
    absolute = np.where(np.isfinite(errors.absolute_error), errors.absolute_error, np.inf)
    weights = _top(absolute, benchmark)
    few = (errors.scored == 0) | (errors.scored < MIN_SHARE * errors.possible)
    if few.any():
        weights[few] = _of_groups(absolute, errors, benchmark)[few]
    return weights


def errors_by_series(origins: Sequence[Origin], without: Sequence[Matrix], series: int) -> Matrix:
    """What the average missed at each rolling origin and lag (series, origins × lags), the recorded demand minus the
    average of the weights learned without that origin, in units of the series' scale at the origin. NaN where nothing
    was scored or the series has no scale: that says nothing, not that the forecast was right."""
    missed = []
    for origin, weights in zip(origins, without, strict=True):
        found = np.full((series, origin.recorded.shape[1]), np.nan)
        usable = np.isfinite(origin.scale) & (origin.scale > 0)
        unit = np.where(usable, origin.scale, 1.0)[:, None]
        error = np.where(origin.scored, origin.recorded, 0.0) - blend(origin.point, weights[origin.series])
        found[origin.series] = np.where(origin.scored & usable[:, None], error / unit, np.nan)
        missed.append(found)
    return np.concatenate(missed, axis=1)


def average_error(
    origins: Sequence[Origin], weights: Sequence[Matrix], series: int, settings: BacktestSettings
) -> npt.NDArray[np.float64]:
    """The absolute error of the average of each series at the decision lag over the rolling origins, each origin with
    its own of `weights`."""
    first, last = settings.decision_lag
    total: npt.NDArray[np.float64] = np.zeros(series)
    for origin, used in zip(origins, weights, strict=True):
        point = blend(origin.point, used[origin.series])[:, first - 1 : last]
        scored = origin.scored[:, first - 1 : last]
        recorded = np.where(scored, origin.recorded[:, first - 1 : last], 0.0)
        total[origin.series] += np.where(scored, np.abs(point - recorded), 0.0).sum(axis=1)
    return total


def keeps(
    before: Matrix, without: Sequence[Matrix], origins: Sequence[Origin], settings: BacktestSettings, margin: float
) -> npt.NDArray[np.bool_]:
    """The series that keep the weights `before` of an earlier run (series, model; a row of zeros for a series without
    any): those whose new choice is not better by `margin`, a share of the old error, over the rolling origins. The new
    choice is judged with the weights learned `without` each origin, as an average is everywhere else. A series with
    nothing scored keeps what it had."""
    count = len(before)
    old = average_error(origins, [before] * len(origins), count, settings)
    new = average_error(origins, without, count, settings)
    kept: npt.NDArray[np.bool_] = before.any(axis=1) & ~(new < (1 - margin) * old)
    return kept


def pin_of(series: pa.Table, pins: Sequence[Mapping[str, str]]) -> Indices:
    """The position in `pins` of the one each of `series` has, or -1. A pin has the series whose keys are all as it
    says. The one with the most keys wins, then the first."""
    found: Indices = np.full(series.num_rows, -1, dtype=np.int64)
    if not pins:
        return found
    codes = {
        key: np.array(series.column(key).to_pylist(), dtype=object)
        for key in {key for pin in pins for key in pin}
        if key in series.column_names
    }
    # From the weakest to the strongest, so the last one written is the one that wins.
    for number in sorted(range(len(pins)), key=lambda number: (len(pins[number]), -number)):
        if set(pins[number]) <= set(codes):
            masks = [codes[key] == code for key, code in pins[number].items()]
            found[np.logical_and.reduce(masks)] = number
    return found


def one_model(choice: Indices, models: int) -> Matrix:
    """The weights of a rule that takes a single model per series: all on the one at position `choice`."""
    weights = np.zeros((len(choice), models))
    weights[np.arange(len(choice)), choice] = 1.0
    return weights


def check_weights(weights: Matrix, errors: RollingErrors) -> Matrix:
    if weights.shape != errors.absolute_error.shape or not np.isfinite(weights).all() or (weights < 0).any():
        raise ValueError("a rule gives every series a weight, zero or more, for each model")
    if not np.allclose(weights.sum(axis=1), 1.0, rtol=0, atol=1e-9):
        raise ValueError("the weights of a series add up to 1")
    return weights


def weights_without(
    known: Panel, origins: Sequence[Origin], scopes: Scopes, settings: BacktestSettings, weigh: Weigh
) -> list[Matrix]:
    """For each rolling origin, the weights `weigh` gives from the others: those that forecast none of its periods, or
    all the others when each of them does (a step shorter than the horizon). A single origin has only its own."""
    found = []
    for number, left_out in enumerate(origins):
        others = [origin for k, origin in enumerate(origins) if k != number] or list(origins)
        apart = [origin for origin in others if abs(origin.cut - left_out.cut) >= settings.horizon]
        others = apart or others
        errors = rolling_errors(known, others, scopes, settings)
        found.append(check_weights(weigh(errors), errors))
    return found


def blend(forecasts: npt.NDArray[np.float64], weights: Matrix) -> npt.NDArray[np.float64]:
    """The weighted average of `forecasts` (model, series, ...), with `weights` (series, model). The average of
    quantiles that do not decrease does not decrease either."""
    made = np.zeros(forecasts.shape[1:])
    for number, one in enumerate(forecasts):
        made += weigh_one(one, weights[:, number])
    return made


def weigh_one(forecast: npt.NDArray[np.float64], weight: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    """What one model adds to the average: `forecast` (series, ...) by its weight for each series."""
    return forecast * weight.reshape(-1, *[1] * (forecast.ndim - 1))


def members(weights: Matrix, models: Sequence[str]) -> list[str]:
    """What names the models of each series, such as `ets+lgbm`: in alphabetical order, so one set has one name."""
    order = sorted(range(len(models)), key=lambda number: models[number])
    used, which = np.unique(weights[:, order] > 0, axis=0, return_inverse=True)
    names = ["+".join(models[order[k]] for k in np.flatnonzero(row)) for row in used]
    return [names[number] for number in which.reshape(-1)]


def _top(absolute: Matrix, benchmark: int) -> Matrix:
    """The weights of each row of `absolute` (rows, models)."""
    rows = np.arange(len(absolute))
    naive = absolute[:, benchmark]
    left = np.where(absolute <= naive[:, None], absolute, np.inf)
    best = np.argsort(left, axis=1, kind="stable")[:, :TOP]
    error = np.take_along_axis(left, best, axis=1)
    lowest = error[:, :1]
    error = np.where(error <= LIMIT * lowest, error, np.inf)  # a best error of zero leaves only those without error
    with np.errstate(divide="ignore", invalid="ignore"):  # relative to the best: none is too small to invert
        relative = np.where(lowest > 0, lowest / error, (error == 0).astype(np.float64))
    weights = np.zeros_like(absolute)
    np.put_along_axis(weights, best, relative / relative.sum(axis=1, keepdims=True), axis=1)
    alone = ~(left.min(axis=1) < naive)  # nothing beats it, or there is nothing to compare
    weights[alone] = 0.0
    weights[rows[alone], benchmark] = 1.0
    return weights


def _of_groups(absolute: Matrix, errors: RollingErrors, benchmark: int) -> Matrix:
    """The weights of each series' group."""
    demand_class = errors.scopes.demand_class.astype(np.int64)
    says: Indices = np.flatnonzero(errors.scored > 0)
    value = np.ones(len(absolute)) if errors.scopes.unit_value is None else errors.scopes.unit_value

    def of(inside: npt.NDArray[np.bool_]) -> Matrix:
        rows = says[inside[says]]
        worth = value[rows] if value[rows].sum() > 0 else np.ones(len(rows))
        used = worth > 0  # an error that is not a number must not count as none in a series without value
        found: Matrix = _top((absolute[rows][used] * worth[used][:, None]).sum(axis=0)[None], benchmark)[0]
        return found

    every = np.ones(len(absolute), dtype=bool)
    overall = of(every)
    weights = np.tile(overall, (len(absolute), 1))
    for code in np.unique(demand_class):
        in_class = demand_class == code
        if in_class[says].sum() < MIN_SERIES:
            continue
        weights[in_class] = of(in_class)
        for value_a in (False, True):
            group = in_class & (errors.scopes.value_a == value_a)
            if group[says].sum() >= MIN_SERIES:
                weights[group] = of(group)
    return weights
