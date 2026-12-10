"""Forecast accuracy metrics (04-forecasting-engine §6, testing-strategy §5).

Arrays are shaped (series, periods); quantile forecasts are (series, periods, quantiles). Every metric is
computed over the whole scope, never as an average of per-series ratios, except MASE, which is scale-free
per series by definition. A scope whose actuals sum to zero has no WAPE, bias or pinball loss (None): use
the absolute error and the share of periods forecast above zero instead.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import numpy.typing as npt

Matrix = npt.NDArray[np.float64]

INTERVAL_80 = (0.1, 0.9)


def _same_shape(*arrays: Matrix) -> None:
    shapes = {a.shape for a in arrays}
    if len(shapes) != 1:
        raise ValueError(f"arrays must have the same shape, got {sorted(shapes)}")


def _ratio(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if denominator > 0 else None


def wape(actual: Matrix, forecast: Matrix, weight: Matrix | None = None) -> float | None:
    """Σ w·|F − A| / Σ w·A, with w the value of a unit of each series (value-weighted) or 1."""
    _same_shape(actual, forecast)
    w = np.ones(actual.shape[0]) if weight is None else weight
    if w.shape != (actual.shape[0],):
        raise ValueError(f"weight must have one value per series, got shape {w.shape}")
    return _ratio(float((w[:, None] * np.abs(forecast - actual)).sum()), float((w[:, None] * actual).sum()))


def bias(actual: Matrix, forecast: Matrix) -> float | None:
    """Σ (F − A) / Σ A: positive means over-forecasting."""
    _same_shape(actual, forecast)
    return _ratio(float((forecast - actual).sum()), float(actual.sum()))


def absolute_error(actual: Matrix, forecast: Matrix) -> float:
    _same_shape(actual, forecast)
    return float(np.abs(forecast - actual).sum())


def share_forecast_above_zero(forecast: Matrix) -> float:
    return float((forecast > 0).mean()) if forecast.size else 0.0


def mase(history: Matrix, actual: Matrix, forecast: Matrix, season_length: int) -> float | None:
    """Mean over series of MAE / in-sample MAE of the seasonal naive forecast.

    The lag is season_length, or 1 when the history is not longer than a season. Series whose history
    never changes at that lag have no scale and are left out; None if no series has a scale.
    """
    _same_shape(actual, forecast)
    if history.shape[0] != actual.shape[0]:
        raise ValueError(f"history and actuals must have the same series, got shape {history.shape} and {actual.shape}")
    lag = season_length if history.shape[1] > season_length else 1
    if history.shape[1] <= lag:
        return None
    scale = np.abs(history[:, lag:] - history[:, :-lag]).mean(axis=1)
    error = np.abs(forecast - actual).mean(axis=1)
    scaled = scale > 0
    return float((error[scaled] / scale[scaled]).mean()) if scaled.any() else None


def pinball(actual: Matrix, quantile_forecasts: Matrix, quantiles: Sequence[float]) -> float | None:
    """Mean over quantiles of Σ pinball loss / Σ A (a scaled CRPS approximation)."""
    if quantile_forecasts.shape != (*actual.shape, len(quantiles)):
        raise ValueError(
            f"quantile forecasts must have shape {(*actual.shape, len(quantiles))}, got {quantile_forecasts.shape}"
        )
    total = float(actual.sum())
    if total <= 0:
        return None
    q = np.asarray(quantiles, dtype=np.float64)
    error = actual[..., None] - quantile_forecasts
    loss = np.maximum(q * error, (q - 1) * error)
    return float((loss.sum(axis=(0, 1)) / total).mean())


def coverage(actual: Matrix, lower: Matrix, upper: Matrix) -> float:
    """Share of actuals inside [lower, upper]."""
    _same_shape(actual, lower, upper)
    return float(((actual >= lower) & (actual <= upper)).mean()) if actual.size else 0.0


def score(
    history: Matrix,
    actual: Matrix,
    forecast: Matrix,
    quantile_forecasts: Matrix,
    quantiles: Sequence[float],
    *,
    weight: Matrix,
    season_length: int,
) -> dict[str, float | None]:
    """Every metric of the benchmark suite for one model on one scope."""
    if not all(q in quantiles for q in INTERVAL_80):
        raise ValueError(f"quantiles must include 0.1 and 0.9 for the 80 % interval, got {tuple(quantiles)}")
    lower = quantile_forecasts[..., list(quantiles).index(INTERVAL_80[0])]
    upper = quantile_forecasts[..., list(quantiles).index(INTERVAL_80[1])]
    return {
        "wape": wape(actual, forecast, weight),
        "bias": bias(actual, forecast),
        "mase": mase(history, actual, forecast, season_length),
        "pinball": pinball(actual, quantile_forecasts, quantiles),
        "coverage_80": coverage(actual, lower, upper),
        "absolute_error": absolute_error(actual, forecast),
        "share_forecast_above_zero": share_forecast_above_zero(forecast),
    }
