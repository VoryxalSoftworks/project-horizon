"""The forecast of a run: each series by the model the backtest chose for it (04-forecasting-engine §6, §12.1).

The model sees the whole history of the panel, cleansed as at every backtest origin, and forecasts the periods
after it. Series are computed in blocks, so memory stays at one block, and the blocks go to a `Runner`, so the
same code runs on one core, on several or on a cluster. A block's series are grouped by their model: each model
is called once per block with all of its series.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial

import numpy as np

from horizon.ml.backtest import Indices, Model, Runner, known_series
from horizon.ml.classification import classify
from horizon.ml.cleansing import CleansingSettings, cleanse, training_target
from horizon.ml.metrics import Matrix
from horizon.ml.panel import SEASON_LENGTH, Panel, Periods, blocks, periods_after

METHOD = "chosen-model-1"  # changes with any change to the numbers this module gives


@dataclass(frozen=True, slots=True)
class Future:
    """The forecast of the series with a known period. `model` is a position in the models, per row."""

    series: Indices  # rows of the panel
    model: Indices
    periods: Periods  # first day of each period forecast
    point: Matrix  # (series, horizon)
    quantiles: np.ndarray  # (series, horizon, quantiles)


def forecast_future(
    panel: Panel,
    choice: Indices,
    models: Mapping[str, Model],
    *,
    horizon: int,
    quantiles: Sequence[float],
    cleansing: CleansingSettings,
    runner: Runner = map,
) -> Future:
    """Forecast `horizon` periods after `panel` for every series with a known period, each with the model at
    position `choice[row]` of `models`. A series without a known period has no forecast."""
    count = panel.series.num_rows
    if choice.shape != (count,) or ((choice < 0) | (choice >= len(models))).any():
        raise ValueError("a choice is the position of one of the models for every series")
    if not len(panel.periods):
        raise ValueError("a forecast needs a history")
    parts = list(blocks(panel))
    function = partial(
        _forecast_part,
        choice=choice,
        models=dict(models),
        horizon=horizon,
        quantiles=tuple(quantiles),
        cleansing=cleansing,
    )
    done = list(runner(function, (_part(panel, rows) for rows in parts)))
    return Future(
        np.concatenate([future.series + rows.start for future, rows in zip(done, parts, strict=True)]),
        np.concatenate([future.model for future in done]),
        periods_after(panel.bucket, panel.periods[-1], horizon),
        np.concatenate([future.point for future in done]),
        np.concatenate([future.quantiles for future in done]),
    )


@dataclass(frozen=True, slots=True)
class _Part:
    panel: Panel
    start: int


def _part(panel: Panel, rows: slice) -> _Part:
    series = panel.series.slice(rows.start, rows.stop - rows.start)
    return _Part(Panel(series, panel.bucket, panel.periods, panel.quantity[rows], panel.state[rows]), rows.start)


def _forecast_part(
    part: _Part,
    *,
    choice: Indices,
    models: dict[str, Model],
    horizon: int,
    quantiles: tuple[float, ...],
    cleansing: CleansingSettings,
) -> Future:
    panel = part.panel
    target = training_target(panel, cleanse(panel, classify(panel), cleansing))
    series = known_series(panel, len(panel.periods))
    chosen = choice[part.start + series]
    point = np.empty((len(series), horizon))
    spread = np.empty((len(series), horizon, len(quantiles)))
    season = SEASON_LENGTH[panel.bucket]
    for number, (name, model) in enumerate(models.items()):
        rows = np.flatnonzero(chosen == number)
        if not len(rows):
            continue
        made = model(target[series[rows]], horizon=horizon, season_length=season, quantiles=quantiles)
        if made.point.shape != (len(rows), horizon) or made.quantiles.shape != (len(rows), horizon, len(quantiles)):
            raise ValueError(f"{name} gave forecasts of the wrong shape")
        if not (np.isfinite(made.point).all() and np.isfinite(made.quantiles).all()):
            raise ValueError(f"{name} gave a forecast that is not a number")
        if (made.point < 0).any() or (made.quantiles < 0).any() or (np.diff(made.quantiles, axis=2) < 0).any():
            raise ValueError(f"{name} gave a negative forecast or quantiles that decrease")
        point[rows], spread[rows] = made.point, made.quantiles
    return Future(series, chosen, np.empty(0, dtype="datetime64[D]"), point, spread)
