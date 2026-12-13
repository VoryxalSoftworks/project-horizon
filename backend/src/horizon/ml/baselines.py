"""Seasonal naive: the benchmark every model must beat (04-forecasting-engine §5).

Implemented in numpy so the benchmark harness needs no forecasting library; `statsforecast` arrives with
the challengers (`horizon.ml.challengers`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from horizon.ml.metrics import Matrix, known_span


@dataclass(frozen=True, slots=True)
class Forecast:
    point: Matrix  # (series, horizon)
    quantiles: Matrix  # (series, horizon, quantiles), non-negative and ordered


def seasonal_naive(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """Repeat the last season; repeat the last value when the history is not longer than a season.

    NaN periods are unknown: a series' history starts at its first known period, and an unknown period of the
    last season takes the value of the season before, or else the last known value. A series with no known
    period gets NaN. A period whose returns exceeded its sales is repeated as zero.

    Quantiles add the quantiles of each series' in-sample residuals at the same lag to the point
    forecast, clipped at zero.
    """
    if history.shape[1] == 0:
        raise ValueError("seasonal naive needs at least one period of history")
    if horizon < 1:
        raise ValueError(f"horizon must be positive, got {horizon}")
    count = len(history)
    lags = np.where(known_span(history) > season_length, season_length, 1)
    point = np.empty((count, horizon))
    shift = np.empty((count, len(quantiles)))
    for lag in np.unique(lags):
        rows = lags == lag
        known = history[rows]
        point[rows] = np.maximum(_last_season(known, lag)[:, np.arange(horizon) % lag], 0.0)
        shift[rows] = _quantiles(known[:, lag:] - known[:, :-lag], quantiles)
    return Forecast(point=point, quantiles=np.maximum(point[:, :, None] + shift[:, None, :], 0.0))


def _last_season(history: Matrix, lag: int) -> Matrix:
    """The latest known value at each position of the season that ends with the history."""
    count, periods = history.shape
    seasons = -(-periods // lag)
    padded = np.full((count, seasons * lag), np.nan)
    padded[:, -periods:] = history
    last = _last_known(padded.reshape(count, seasons, lag))
    return np.where(np.isfinite(last), last, _last_known(history[:, :, None]))


def _last_known(values: Matrix) -> Matrix:
    """The last value along the middle axis that is not NaN, or NaN."""
    position = values.shape[1] - 1 - np.argmax(np.isfinite(values)[:, ::-1], axis=1)
    return np.take_along_axis(values, position[:, None, :], axis=1)[:, 0, :]


def _quantiles(values: Matrix, quantiles: Sequence[float]) -> Matrix:
    """`np.quantile` of every row without its NaNs, 0 for a row with nothing else. `np.nanquantile` takes the
    rows one by one."""
    ordered = np.sort(values, axis=1)  # NaNs last
    count = np.isfinite(ordered).sum(axis=1)
    if not count.any():
        return np.zeros((len(values), len(quantiles)))
    at = np.maximum(count - 1, 0)[:, None] * np.asarray(quantiles, dtype=np.float64)
    below = np.floor(at).astype(np.int64)
    above = np.minimum(below + 1, np.maximum(count - 1, 0)[:, None])
    low, high = np.take_along_axis(ordered, below, axis=1), np.take_along_axis(ordered, above, axis=1)
    part = at - below
    # As numpy interpolates: from the nearer end, so that the result is the same to the last bit.
    between = np.where(part >= 0.5, high - (high - low) * (1 - part), low + (high - low) * part)
    return np.where(count[:, None] > 0, between, 0.0)
