"""Seasonal naive: the benchmark every model must beat (04-forecasting-engine §5).

Implemented in numpy so the benchmark harness needs no forecasting library; `statsforecast` arrives with
the first challenger models.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from horizon.ml.metrics import Matrix


@dataclass(frozen=True, slots=True)
class Forecast:
    point: Matrix  # (series, horizon)
    quantiles: Matrix  # (series, horizon, quantiles), non-negative and ordered


def seasonal_naive(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """Repeat the last season; repeat the last value when the history is not longer than a season.

    Quantiles add the quantiles of each series' in-sample residuals at the same lag to the point
    forecast, clipped at zero.
    """
    periods = history.shape[1]
    if periods == 0:
        raise ValueError("seasonal naive needs at least one period of history")
    if horizon < 1:
        raise ValueError(f"horizon must be positive, got {horizon}")
    lag = season_length if periods > season_length else 1
    point = history[:, periods - lag + np.arange(horizon) % lag]
    residuals = history[:, lag:] - history[:, :-lag] if periods > lag else np.zeros((history.shape[0], 1))
    shift = np.quantile(residuals, np.asarray(quantiles, dtype=np.float64), axis=1).T  # (series, quantiles)
    return Forecast(point=point, quantiles=np.maximum(point[:, :, None] + shift[:, None, :], 0.0))
