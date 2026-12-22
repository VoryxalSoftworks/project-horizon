"""The global LightGBM model (04-forecasting-engine §5, §5.1; #27): one model trained on every series of an
origin, which learns across series what one series alone cannot show, such as the effect of a holiday.

**Features** (`frames`, the one pipeline for the backtest's origins and the final forecast; `mlforecast` builds
the lags and windows):
- lags 1 to 4 and the seasonal lag of the scaled target, its rolling mean over 4, 13 and a season, and its
  rolling standard deviation over 13;
- the series' demand class, as classified at the origin;
- the calendar features of the series' location in the forecast period (`Panel.ahead`): holidays, commercial
  dates and tenant events, known ahead, and only those known at the run's as-of date.

**Target:** the cleansed history, divided by the series' scale (the mean of its known demand over the last season,
or over all of it), so that large and small series share one model.

**Models:** one LightGBM per quantile, with the quantile objective; the median is the point forecast. Forecasts are
recursive: the lags of later periods are the model's own forecasts. Quantiles are sorted, so they never decrease,
and none is below zero.

**Cost:** at most `MAX_ROWS` training rows, the latest periods of every series first, then a fixed sample. Training
is deterministic (`deterministic` and a fixed seed), so the same inputs give the same forecast, whatever the number of
threads: at most `MAX_THREADS`, and never more than the processors the process may use (`horizon.ml.cpus`). Trainings
that do not fit in those processors take turns.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt
import polars as pl
from lightgbm import LGBMRegressor
from mlforecast import MLForecast
from mlforecast.lag_transforms import RollingMean, RollingStd

from horizon.ml.backtest import GlobalInputs
from horizon.ml.baselines import Forecast
from horizon.ml.cpus import reserved
from horizon.ml.metrics import Matrix

METHOD = "lgbm-global-1"  # changes with any change to the numbers this module gives
NAME = "lgbm"
MAX_ROWS = 2_000_000  # training rows at one origin
MIN_PERIODS = 8  # per series, before the cap thins the series out
SEED = 20261220
MAX_THREADS = 4  # more gain almost nothing


def scale_of(history: Matrix, season_length: int) -> npt.NDArray[np.float64]:
    """Each series' scale: the mean of its known demand over the last season, else over all of it; 1 for none."""
    recent = history[:, -season_length:]
    known = np.isfinite(recent)
    recent_mean = np.divide(
        np.where(known, np.maximum(recent, 0.0), 0.0).sum(axis=1),
        known.sum(axis=1),
        out=np.zeros(len(history)),
        where=known.sum(axis=1) > 0,
    )
    every = np.isfinite(history)
    overall = np.divide(
        np.where(every, np.maximum(history, 0.0), 0.0).sum(axis=1),
        every.sum(axis=1),
        out=np.zeros(len(history)),
        where=every.sum(axis=1) > 0,
    )
    scale = np.where(recent_mean > 0, recent_mean, overall)
    return np.where(scale > 0, scale, 1.0)


@dataclass(frozen=True, slots=True)
class Frames:
    """The model's frames at one origin: the history in long form, which rows train, and the periods ahead."""

    history: pl.DataFrame  # unique_id, ds, y (scaled, gaps filled), demand_class, features
    train: npt.NDArray[np.bool_]  # (history rows,): known, recent and within the cap
    ahead: pl.DataFrame | None  # unique_id, ds, features for the forecast periods
    scale: npt.NDArray[np.float64]  # (series,)


def frames(
    history: Matrix, inputs: GlobalInputs, *, horizon: int, season_length: int, max_rows: int = MAX_ROWS
) -> Frames:
    """The frames of `history` (series, periods; NaN unknown) at `inputs.cut`. A series starts at its first known
    period; a later unknown period takes the last known value and does not train."""
    count, periods = history.shape
    scale = scale_of(history, season_length)
    known = np.isfinite(history)
    first = np.where(known.any(axis=1), np.argmax(known, axis=1), periods)
    filled = _forward_fill(history)
    keep = max(MIN_PERIODS, max_rows // max(count, 1))
    ids, days, values, trains, classes = [], [], [], [], []
    for row in range(count):
        if first[row] >= periods:
            continue
        span = np.arange(first[row], periods)
        ids.append(np.full(len(span), row, dtype=np.int64))
        days.append(span.astype(np.int64))
        values.append(filled[row, span] / scale[row])
        recent = span >= periods - keep
        trains.append(known[row, span] & recent)
        classes.append(np.full(len(span), inputs.demand_class[row], dtype=np.int8))
    if not ids:
        raise ValueError("a global model needs a series with a known period")
    unique_id, ds = np.concatenate(ids), np.concatenate(days)
    train = np.concatenate(trains)
    if (chosen := int(train.sum())) > max_rows:
        rng = np.random.default_rng(SEED)
        drop = rng.choice(np.flatnonzero(train), size=chosen - max_rows, replace=False)
        train[drop] = False
    columns: dict[str, object] = {
        "unique_id": unique_id,
        "ds": ds,
        "y": np.concatenate(values),
        "demand_class": np.concatenate(classes),
    }
    future = None
    if inputs.ahead is not None:
        offset = inputs.cut - periods  # the history's first period on the axis of `ahead`
        past = inputs.ahead.at(unique_id, ds + offset)
        columns.update({name: past[:, k] for k, name in enumerate(inputs.ahead.names)})
        ahead_ids = np.repeat(np.unique(unique_id), horizon)
        ahead_ds = np.tile(np.arange(periods, periods + horizon, dtype=np.int64), len(np.unique(unique_id)))
        values_ahead = inputs.ahead.at(ahead_ids, ahead_ds + offset)
        named = {name: values_ahead[:, k] for k, name in enumerate(inputs.ahead.names)}
        future = pl.DataFrame({"unique_id": ahead_ids, "ds": ahead_ds, **named})
    return Frames(pl.DataFrame(columns), train, future, scale)


def lgbm(
    history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float], inputs: GlobalInputs
) -> Forecast:
    """Train on every series of `history` and forecast `horizon` periods of each, with `quantiles`."""
    if not len(history):
        return Forecast(np.empty((0, horizon)), np.empty((0, horizon, len(quantiles))))
    levels = sorted({*quantiles, 0.5})
    with reserved(MAX_THREADS) as threads:  # the frames too: a training that waits does not hold them in memory
        made = frames(history, inputs, horizon=horizon, season_length=season_length)
        found = _train_and_predict(made, levels, horizon=horizon, season_length=season_length, threads=threads)
    rows = found.get_column("unique_id").to_numpy().reshape(-1, horizon)[:, 0]
    out = np.zeros((len(history), horizon, len(levels)))
    for k, level in enumerate(levels):
        out[rows, :, k] = found.get_column(_name(level)).to_numpy().reshape(-1, horizon)
    out = np.sort(np.maximum(out * made.scale[:, None, None], 0.0), axis=2)
    point = out[:, :, levels.index(0.5)]
    return Forecast(point, out[:, :, [levels.index(q) for q in quantiles]])


def _train_and_predict(
    made: Frames, levels: Sequence[float], *, horizon: int, season_length: int, threads: int
) -> pl.DataFrame:
    """The scaled forecast of each level, by series and period."""
    forecaster = MLForecast(
        models={_name(q): _regressor(q, threads) for q in levels},
        freq=1,
        lags=sorted({1, 2, 3, 4, season_length}),
        lag_transforms={1: [RollingMean(4), RollingMean(13), RollingMean(season_length), RollingStd(13)]},
        num_threads=1,
    )
    x, y = forecaster.preprocess(
        made.history, static_features=["demand_class"], dropna=False, return_X_y=True, as_numpy=True
    )
    forecaster.fit_models(np.asarray(x)[made.train], np.asarray(y)[made.train])
    return forecaster.predict(horizon, X_df=made.ahead).sort(["unique_id", "ds"])


def _regressor(quantile: float, threads: int) -> LGBMRegressor:
    return LGBMRegressor(
        objective="quantile",
        alpha=quantile,
        n_estimators=300,
        learning_rate=0.05,
        num_leaves=31,
        min_child_samples=20,
        subsample=0.8,
        subsample_freq=1,
        colsample_bytree=0.8,
        random_state=SEED,
        n_jobs=threads,
        deterministic=True,
        force_row_wise=True,
        verbose=-1,
    )


def _name(quantile: float) -> str:
    return f"q{round(1000 * quantile)}"


def _forward_fill(history: Matrix) -> Matrix:
    filled = history.copy()
    for period in range(1, filled.shape[1]):
        gap = ~np.isfinite(filled[:, period])
        filled[gap, period] = filled[gap, period - 1]
    return filled
