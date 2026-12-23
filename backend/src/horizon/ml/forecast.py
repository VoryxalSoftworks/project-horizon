"""The forecast of a run: each series by the model the backtest chose for it (04-forecasting-engine §6, §12.1).

The model sees the whole history of the panel, cleansed as at every backtest origin, and forecasts the periods
after it. A panel with `stock` has the stockouts that inventory finds filled too (`horizon.ml.stockouts`; #353), as at
the origins. Series are computed in blocks, so memory stays at one block, and the blocks go to a `Runner`, so the
same code runs on one core, on several or on a cluster. A block's series are grouped by their model: each model
is called once per block with all of its series.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial

import numpy as np
import numpy.typing as npt

from horizon.ml.backtest import AnyModel, GlobalModel, Indices, Model, Runner, checked, global_inputs, known_series
from horizon.ml.cleansing import CleansingSettings, cleanse, training_target
from horizon.ml.metrics import Matrix, naive_scale
from horizon.ml.panel import SEASON_LENGTH, Panel, Periods, blocks, periods_after
from horizon.ml.stockouts import mark_stockouts

METHOD = "chosen-model-1"  # changes with any change to the numbers this module gives


@dataclass(frozen=True, slots=True)
class Future:
    """The forecast of the series with a known period. `model` is a position in the models, per row."""

    series: Indices  # rows of the panel
    model: Indices
    periods: Periods  # first day of each period forecast
    point: Matrix  # (series, horizon)
    quantiles: np.ndarray  # (series, horizon, quantiles)
    scale: npt.NDArray[np.float64]  # (series,): the error of seasonal naive on the history; NaN or 0 for none


def forecast_future(
    panel: Panel,
    choice: Indices,
    models: Mapping[str, AnyModel],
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
    trained = {
        number: (name, model)
        for number, (name, model) in enumerate(models.items())
        if isinstance(model, GlobalModel) and (choice == number).any()
    }
    local = {name: (None if isinstance(model, GlobalModel) else model) for name, model in models.items()}
    parts = list(blocks(panel))
    function = partial(
        _forecast_part,
        choice=choice,
        models=local,
        horizon=horizon,
        quantiles=tuple(quantiles),
        cleansing=cleansing,
        keep_history=bool(trained),
    )
    done = list(runner(function, (_part(panel, rows) for rows in parts)))
    series = np.concatenate([part.future.series + rows.start for part, rows in zip(done, parts, strict=True)])
    chosen = np.concatenate([part.future.model for part in done])
    point = np.concatenate([part.future.point for part in done])
    spread = np.concatenate([part.future.quantiles for part in done])
    scale = np.concatenate([part.future.scale for part in done])
    if trained:
        history = np.concatenate([part.history for part in done])
        inputs = global_inputs(panel, series, np.concatenate([part.demand_class for part in done]), len(panel.periods))
        for number, (name, model) in trained.items():
            made = checked(
                name,
                model.forecast(
                    history,
                    horizon=horizon,
                    season_length=SEASON_LENGTH[panel.bucket],
                    quantiles=quantiles,
                    inputs=inputs,
                ),
                (len(series), horizon),
                len(quantiles),
            )
            rows = chosen == number
            point[rows], spread[rows] = made.point[rows], made.quantiles[rows]
    return Future(series, chosen, periods_after(panel.bucket, panel.periods[-1], horizon), point, spread, scale)


@dataclass(frozen=True, slots=True)
class _Part:
    panel: Panel
    start: int


@dataclass(frozen=True, slots=True)
class _Done:
    future: Future  # with the rows of global models left to fill
    history: Matrix  # (series, periods): the cleansed target, kept for a global model; empty otherwise
    demand_class: npt.NDArray[np.int8]  # (series,)


def _part(panel: Panel, rows: slice) -> _Part:
    """A part for the runner, without the features known ahead: only global models read them, here."""
    return _Part(panel.rows(rows).with_ahead(None), rows.start)


def _forecast_part(
    part: _Part,
    *,
    choice: Indices,
    models: dict[str, Model | None],
    horizon: int,
    quantiles: tuple[float, ...],
    cleansing: CleansingSettings,
    keep_history: bool = False,
) -> _Done:
    """Forecast the series of the local models; a global model's (None here) are filled after."""
    panel, classes, _ = mark_stockouts(part.panel, cleansing)
    target = training_target(panel, cleanse(panel, classes, cleansing))
    series = known_series(panel, len(panel.periods))
    chosen = choice[part.start + series]
    point = np.full((len(series), horizon), np.nan)
    spread = np.full((len(series), horizon, len(quantiles)), np.nan)
    season = SEASON_LENGTH[panel.bucket]
    for number, (name, model) in enumerate(models.items()):
        rows = np.flatnonzero(chosen == number)
        if model is None or not len(rows):
            continue
        made = checked(
            name,
            model(target[series[rows]], horizon=horizon, season_length=season, quantiles=quantiles),
            (len(rows), horizon),
            len(quantiles),
        )
        point[rows], spread[rows] = made.point, made.quantiles
    kept = target[series] if keep_history else np.empty((0, len(panel.periods)))
    scale = naive_scale(target[series], season)
    future = Future(series, chosen, np.empty(0, dtype="datetime64[D]"), point, spread, scale)
    return _Done(future, kept, classes.code[series])
