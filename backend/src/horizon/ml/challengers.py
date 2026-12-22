"""The challengers to seasonal naive, on `statsforecast` and LightGBM (04-forecasting-engine §5, ADR-0008).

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

- **Theta** (`theta`): the Theta method. With two seasons of history or more, statsforecast tests the yearly
  season (autocorrelation at the season's lag, 90 %) and, when it is found, forecasts the series without it and
  puts it back. On weekly series the test rarely passes with less than about four years.
- **Naive family**: `naive` (the last value), `drift` (a random walk with drift), `mean` (the mean of the
  history) and `window_mean` (the mean of the last 13 periods).
- **ARIMA** (`arima`): AutoARIMA over a small non-seasonal space (p and q up to 2, d up to 1, stepwise and
  approximate). It costs about 20 times ETS, so it is in `MODELS`, which the benchmark scores on request, and
  not in `CHALLENGERS`, which a run computes, until the cluster runner splits the series (04 §12).
- **LightGBM** (`lgbm`): one model trained on every series, a `GlobalModel` (`horizon.ml.global_model`, #27).

TSB, Croston, SBA and ADIDA are for intermittent and lumpy demand, but every challenger competes on every
series: the backtest keeps the one with the lowest error.

All but LightGBM follow `horizon.ml.backtest.Model`. A series starts at its first known period; an unknown
period after it
(missing) takes the last known value, since the models need a gapless series. A series too short for a model,
or one it cannot fit, gets the mean of its known periods, with the quantiles of those periods, so every series
has a forecast.
Forecasts are clipped at zero and the quantiles of a period never decrease.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable, Sequence
from functools import partial
from typing import Protocol

import numpy as np
from statsforecast.models import (
    ADIDA,
    TSB,
    AutoARIMA,
    AutoETS,
    CrostonClassic,
    CrostonSBA,
    HistoricAverage,
    Naive,
    RandomWalkWithDrift,
    Theta,
)

from horizon.ml.backtest import AnyModel, GlobalModel
from horizon.ml.baselines import Forecast
from horizon.ml.global_model import NAME, lgbm
from horizon.ml.metrics import Matrix

MIN_ETS_PERIODS = 8  # AutoETS refuses shorter series, and its variance divides by zero at 7
ETS_SPACE = "ZZN"  # error and trend chosen by AICc, no season
TSB_ALPHA_DEMAND = 0.1  # smoothing of the demand size
TSB_ALPHA_PROBABILITY = 0.1  # smoothing of the probability of a demand
MIN_ARIMA_PERIODS = 8  # as for ETS: fewer periods leave too little to choose an order from
MIN_INTERVAL_PERIODS = 3  # a prediction interval needs at least two one-step errors
WINDOW = 13  # periods of `window_mean`, a quarter of weekly demand
MIN_WINDOW_ERRORS = 8  # whole-window errors needed for `window_mean` quantiles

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


def theta(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """Theta per series, with the yearly season where statsforecast's test finds it. Quantiles from its own
    prediction interval, as for ETS."""
    return _per_series(history, horizon, quantiles, partial(_theta, season_length=season_length))


def naive(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """The last known value, with the prediction interval of a random walk."""
    return _per_series(history, horizon, quantiles, _naive)


def drift(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """A random walk with drift: the last value plus the mean change per period, with its interval."""
    return _per_series(history, horizon, quantiles, _drift)


def mean(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """The mean of the known history, with its prediction interval."""
    return _per_series(history, horizon, quantiles, _historic)


def window_mean(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """The mean of the last 13 known periods. The p50 is the point; the other quantiles add the quantiles of the
    errors the same mean made one period ahead over the history, centred on their median."""
    return _per_series(history, horizon, quantiles, _window_mean)


def arima(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """AutoARIMA per series over a small non-seasonal space, quantiles from its own prediction interval."""
    return _per_series(history, horizon, quantiles, _arima)


# The challengers every forecast run computes, and every model the benchmark scores on request.
CHALLENGERS: dict[str, AnyModel] = {
    "ets": ets,
    "tsb": tsb,
    "croston": croston,
    "sba": sba,
    "adida": adida,
    "theta": theta,
    "naive": naive,
    "drift": drift,
    "mean": mean,
    "window_mean": window_mean,
    NAME: GlobalModel(lgbm),
}
MODELS: dict[str, AnyModel] = {**CHALLENGERS, "arima": arima}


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
    return _with_intervals(AutoETS(model=ETS_SPACE), values, horizon, quantiles)


def _theta(
    values: np.ndarray, horizon: int, quantiles: Sequence[float], *, season_length: int
) -> tuple[np.ndarray, np.ndarray]:
    if values.size < MIN_INTERVAL_PERIODS or np.ptp(values) == 0:
        return _mean(values, horizon, quantiles)
    # The decomposition needs two whole seasons; a multiplicative one, demand above zero everywhere.
    season = season_length if values.size >= 2 * season_length else 1
    decomposition = "multiplicative" if (values > 0).all() else "additive"
    model = Theta(season_length=season, decomposition_type=decomposition)
    return _with_intervals(model, values, horizon, quantiles)


def _naive(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    return _interval_or_mean(Naive(), values, horizon, quantiles)


def _drift(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    return _interval_or_mean(RandomWalkWithDrift(), values, horizon, quantiles)


def _historic(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    return _interval_or_mean(HistoricAverage(), values, horizon, quantiles)


def _arima(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    if values.size < MIN_ARIMA_PERIODS or np.ptp(values) == 0:
        return _mean(values, horizon, quantiles)
    model = AutoARIMA(
        max_p=2, max_q=2, max_d=1, max_P=0, max_Q=0, max_D=0, seasonal=False, stepwise=True, approximation=True
    )
    with warnings.catch_warnings():
        # Its optimiser warns of a possible convergence problem on about every series; the fit is still kept.
        warnings.filterwarnings("ignore", message="possible convergence problem", category=UserWarning)
        return _with_intervals(model, values, horizon, quantiles)


def _window_mean(values: np.ndarray, horizon: int, quantiles: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    if values.size < 2 or np.ptp(values) == 0:
        return _mean(values, horizon, quantiles)
    point = np.full(horizon, values[-WINDOW:].mean())
    # The error of the mean of the WINDOW periods before each period, one period ahead: only whole windows,
    # unless the history has too few of them, then every window from the second period.
    sums = np.concatenate([[0.0], np.cumsum(values)])
    first = WINDOW if values.size - WINDOW >= MIN_WINDOW_ERRORS else 1
    ends = np.arange(first, values.size)
    starts = np.maximum(ends - WINDOW, 0)
    residuals = values[ends] - (sums[ends] - sums[starts]) / (ends - starts)
    shift = np.quantile(residuals, quantiles) - np.median(residuals)  # centred: the p50 is the point
    return point, point[:, None] + shift[None, :]


class _Interval(Protocol):
    def forecast(self, y: np.ndarray, h: int, *, level: list[int]) -> dict[str, np.ndarray]: ...


def _interval_or_mean(
    model: _Interval, values: np.ndarray, horizon: int, quantiles: Sequence[float]
) -> tuple[np.ndarray, np.ndarray]:
    if values.size < MIN_INTERVAL_PERIODS or np.ptp(values) == 0:
        return _mean(values, horizon, quantiles)
    return _with_intervals(model, values, horizon, quantiles)


def _with_intervals(
    model: _Interval, values: np.ndarray, horizon: int, quantiles: Sequence[float]
) -> tuple[np.ndarray, np.ndarray]:
    """The model's point forecast, and quantiles from its own prediction intervals: the interval of level
    1 - 2q gives the quantile q below the median and 1 - q above it; the median is the point forecast."""
    # statsforecast names each interval after the level as it was passed: keep one value per quantile.
    level_of = {q: _level(q) for q in quantiles if q != 0.5}
    fitted = model.forecast(values, h=horizon, level=sorted(set(level_of.values())))
    point = np.asarray(fitted["mean"], dtype=np.float64)
    bands = np.empty((horizon, len(quantiles)))
    for column, q in enumerate(quantiles):
        bands[:, column] = point if q == 0.5 else fitted[f"{'lo' if q < 0.5 else 'hi'}-{level_of[q]}"]
    return point, bands


def _level(quantile: float) -> int:
    """The interval level, in percent, whose bounds are the quantile and its mirror. statsforecast takes
    whole percents (p10 and p90: 80)."""
    level = 100 * abs(1 - 2 * quantile)
    if abs(level - round(level)) > 1e-9:
        raise ValueError(f"interval levels are whole percents only, not {quantile}")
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
