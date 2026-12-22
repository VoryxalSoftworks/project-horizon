"""The challengers to seasonal naive, on `statsforecast` (04-forecasting-engine §5, ADR-0008).

- **ETS** (`ets`): AutoETS over the non-seasonal models, with or without a damped trend (`ZZN`). Seasonal
  naive already carries the yearly season into the per-series choice; the seasonal ETS space costs about
  17 times more per series and waits for the cluster runner (§12).
- **TSB** (`tsb`): Teunter-Syntetos-Babai for intermittent demand. It smooths the demand size and the
  probability of a demand separately, so a series that stops selling decays towards zero.
- **Croston** (`croston`): smooths the demand size and the interval between demands separately, and
  forecasts their ratio.
- **SBA** (`sba`): Croston with the Syntetos-Boylan approximation, which removes Croston's upward bias.
- **ADIDA** (`adida`): sums the demand over blocks of the mean interval between demands, smooths the
  sums, and spreads the result back over the periods.

TSB, Croston, SBA and ADIDA are for intermittent and lumpy demand, but every challenger competes on every
series: the backtest keeps the one with the lowest error.

All follow `horizon.ml.backtest.Model`. A series starts at its first known period; an unknown period after it
(missing) takes the last known value, since the models need a gapless series. A series too short for a model,
or one it cannot fit, gets the mean of its known periods, with the quantiles of those periods, so every series
has a forecast.
Forecasts are clipped at zero and the quantiles of a period never decrease.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Protocol

import numpy as np
from statsforecast.models import ADIDA, TSB, AutoETS, CrostonClassic, CrostonSBA

from horizon.ml.baselines import Forecast
from horizon.ml.metrics import Matrix

MIN_ETS_PERIODS = 8  # AutoETS refuses shorter series, and its variance divides by zero at 7
ETS_SPACE = "ZZN"  # error and trend chosen by AICc, no season
TSB_ALPHA_DEMAND = 0.1  # smoothing of the demand size
TSB_ALPHA_PROBABILITY = 0.1  # smoothing of the probability of a demand

_Fit = Callable[[np.ndarray, int, Sequence[float]], tuple[np.ndarray, np.ndarray]]


def ets(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """AutoETS per series. Quantiles come from the model's own prediction intervals: the interval of level
    1 - 2q gives the quantile q below the median and 1 - q above it; the median is the point forecast."""
    return _per_series(history, horizon, quantiles, _ets)


def tsb(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """TSB per series. Quantiles add the quantiles of the in-sample one-step residuals to the point forecast,
    as seasonal naive does with its residuals: the same width at every lead time, and a p50 that is the point
    plus the median residual, so below the point on an intermittent series (often zero). Calibration (§9)
    corrects both."""
    return _per_series(history, horizon, quantiles, _tsb)


def croston(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """Croston per series, with quantiles from its in-sample residuals as for TSB."""
    return _per_series(history, horizon, quantiles, _croston)


def sba(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """Croston with the Syntetos-Boylan approximation per series, quantiles as for TSB."""
    return _per_series(history, horizon, quantiles, _sba)


def adida(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """ADIDA per series, quantiles as for TSB. Its blocks are as long as the mean interval between demands."""
    return _per_series(history, horizon, quantiles, _adida)


CHALLENGERS = {"ets": ets, "tsb": tsb, "croston": croston, "sba": sba, "adida": adida}


def _per_series(history: Matrix, horizon: int, quantiles: Sequence[float], fit: _Fit) -> Forecast:
    if horizon < 1:
        raise ValueError(f"horizon must be positive, got {horizon}")
    count = len(history)
    point = np.full((count, horizon), np.nan)
    bands = np.full((count, horizon, len(quantiles)), np.nan)
    for row in range(count):
        values = _gapless(history[row])
        if values.size:
            point[row], bands[row] = _fit_or_mean(fit, values, horizon, quantiles)
    point = np.maximum(point, 0.0)
    # Clipped at zero, then never decreasing across the quantiles of a period.
    bands = np.maximum.accumulate(np.maximum(bands, 0.0), axis=2)
    return Forecast(point=point, quantiles=bands)


# What statsforecast raises on a series it cannot fit; anything else is a bug and stops the run.
_CANNOT_FIT = (ValueError, ArithmeticError, NotImplementedError, IndexError, np.linalg.LinAlgError)


def _fit_or_mean(
    fit: _Fit, values: np.ndarray, horizon: int, quantiles: Sequence[float]
) -> tuple[np.ndarray, np.ndarray]:
    """One series' forecast, or the mean of what is known when the model cannot fit it or gives a value that is
    not a number: one odd series must not stop a run of many, nor put NaN into the scores."""
    try:
        point, bands = fit(values, horizon, quantiles)
    except _CANNOT_FIT:
        return _mean(values, horizon, quantiles)
    if not (np.isfinite(point).all() and np.isfinite(bands).all()):
        return _mean(values, horizon, quantiles)
    return point, bands


def _gapless(series: np.ndarray) -> np.ndarray:
    """The series from its first known period, each unknown period after it taking the last known value."""
    known = np.isfinite(series)
    if not known.any():
        return series[:0]
    series = series[int(np.argmax(known)) :]
    known = np.isfinite(series)
    last = np.maximum.accumulate(np.where(known, np.arange(series.size), 0))
    return series[last]


def _mean(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    bands = np.quantile(values, quantiles)
    return np.full(horizon, values.mean()), np.tile(bands, (horizon, 1))


def _ets(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    if values.size < MIN_ETS_PERIODS or np.ptp(values) == 0:
        return _mean(values, horizon, quantiles)  # too short to fit, or nothing to fit
    # statsforecast names each interval after the level as it was passed: keep one value per quantile.
    level_of = {q: _level(q) for q in quantiles if q != 0.5}
    fitted = AutoETS(model=ETS_SPACE).forecast(values, h=horizon, level=sorted(set(level_of.values())))
    mean = np.asarray(fitted["mean"], dtype=np.float64)
    bands = np.empty((horizon, len(quantiles)))
    for column, q in enumerate(quantiles):
        bands[:, column] = mean if q == 0.5 else fitted[f"{'lo' if q < 0.5 else 'hi'}-{level_of[q]}"]
    return mean, bands


def _level(quantile: float) -> int:
    """The interval level, in percent, whose bounds are the quantile and its mirror. statsforecast takes
    whole percents (p10 and p90: 80)."""
    level = 100 * abs(1 - 2 * quantile)
    if abs(level - round(level)) > 1e-9:
        raise ValueError(f"ETS gives quantiles at whole-percent interval levels only, not {quantile}")
    return round(level)


def _tsb(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    return _with_residuals(TSB(alpha_d=TSB_ALPHA_DEMAND, alpha_p=TSB_ALPHA_PROBABILITY), values, horizon, quantiles)


def _croston(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    return _with_residuals(CrostonClassic(), values, horizon, quantiles)


def _sba(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    return _with_residuals(CrostonSBA(), values, horizon, quantiles)


def _adida(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    return _with_residuals(ADIDA(), values, horizon, quantiles)


class _Smoother(Protocol):
    def forecast(self, y: np.ndarray, h: int, *, fitted: bool) -> dict[str, np.ndarray]: ...


def _with_residuals(
    model: _Smoother, values: np.ndarray, horizon: int, quantiles: Sequence[float]
) -> tuple[np.ndarray, np.ndarray]:
    """The model's point forecast, and quantiles that add the quantiles of its in-sample one-step residuals."""
    if values.size < 2 or np.ptp(values) == 0:
        return _mean(values, horizon, quantiles)
    fitted = model.forecast(values, h=horizon, fitted=True)
    mean = np.asarray(fitted["mean"], dtype=np.float64)
    residuals = values - np.asarray(fitted["fitted"], dtype=np.float64)
    residuals = residuals[np.isfinite(residuals)]
    shift = np.quantile(residuals, quantiles) if residuals.size else np.zeros(len(quantiles))
    return mean, mean[:, None] + shift[None, :]
