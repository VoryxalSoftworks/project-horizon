"""The forecast of a run: each series by the models the backtest chose for it, averaged with their weights
(04-forecasting-engine §7, §12.1).

The model sees the whole history of the panel, cleansed as at every backtest origin, and forecasts the periods
after it. A panel with `stock` has the stockouts that inventory finds filled too (`horizon.ml.stockouts`; #353), as at
the origins. Series are computed in blocks, so memory stays at one block, and the blocks go to a `Runner`, so the
same code runs on one core, on several or on a cluster. Each model is called once per block, with every series that it
has a weight for, and only with those.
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
from horizon.ml.selection import weigh_one
from horizon.ml.stockouts import mark_stockouts

METHOD = "chosen-model-1"  # changes with any change to the numbers this module gives


@dataclass(frozen=True, slots=True)
class Future:
    """The forecast of the series with a known period."""

    series: Indices  # rows of the panel
    periods: Periods  # first day of each period forecast
    point: Matrix  # (series, horizon)
    quantiles: np.ndarray  # (series, horizon, quantiles)
    scale: npt.NDArray[np.float64]  # (series,): the error of seasonal naive on the history; NaN or 0 for none


def forecast_future(
    panel: Panel,
    weights: Matrix,
    models: Mapping[str, AnyModel],
    *,
    horizon: int,
    quantiles: Sequence[float],
    cleansing: CleansingSettings,
    runner: Runner = map,
) -> Future:
    """Forecast `horizon` periods after `panel` for every series with a known period: the average of `models`, the
    points and the quantiles, by `weights` (series, model). A series without a known period has no forecast."""
    count = panel.series.num_rows
    if weights.shape != (count, len(models)) or (weights < 0).any() or not (weights.sum(axis=1) > 0).all():
        raise ValueError("every series needs a weight for each model, zero or more, and one above zero")
    if not len(panel.periods):
        raise ValueError("a forecast needs a history")
    trained = {
        number: (name, model)
        for number, (name, model) in enumerate(models.items())
        if isinstance(model, GlobalModel) and (weights[:, number] > 0).any()
    }
    local = {name: (None if isinstance(model, GlobalModel) else model) for name, model in models.items()}
    parts = list(blocks(panel))
    function = partial(
        _forecast_part,
        weights=weights,
        models=local,
        horizon=horizon,
        quantiles=tuple(quantiles),
        cleansing=cleansing,
        keep_history=bool(trained),
    )
    done = list(runner(function, (_part(panel, rows) for rows in parts)))
    series = np.concatenate([part.future.series + rows.start for part, rows in zip(done, parts, strict=True)])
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
            share = weights[series, number]
            point += weigh_one(made.point, share)
            spread += weigh_one(made.quantiles, share)
    return Future(series, periods_after(panel.bucket, panel.periods[-1], horizon), point, spread, scale)


@dataclass(frozen=True, slots=True)
class _Part:
    panel: Panel
    start: int


@dataclass(frozen=True, slots=True)
class _Done:
    future: Future  # without what the global models add
    history: Matrix  # (series, periods): the cleansed target, kept for a global model; empty otherwise
    demand_class: npt.NDArray[np.int8]  # (series,)


def _part(panel: Panel, rows: slice) -> _Part:
    """A part for the runner, without the features known ahead: only global models read them, here."""
    return _Part(panel.rows(rows).with_ahead(None), rows.start)


def _forecast_part(
    part: _Part,
    *,
    weights: Matrix,
    models: dict[str, Model | None],
    horizon: int,
    quantiles: tuple[float, ...],
    cleansing: CleansingSettings,
    keep_history: bool = False,
) -> _Done:
    """What the local models give; a global model's part (None here) is added after."""
    panel, classes, _ = mark_stockouts(part.panel, cleansing)
    target = training_target(panel, cleanse(panel, classes, cleansing))
    series = known_series(panel, len(panel.periods))
    share = weights[part.start + series]
    point = np.zeros((len(series), horizon))
    spread = np.zeros((len(series), horizon, len(quantiles)))
    season = SEASON_LENGTH[panel.bucket]
    for number, (name, model) in enumerate(models.items()):
        rows = np.flatnonzero(share[:, number] > 0)
        if model is None or not len(rows):
            continue
        made = checked(
            name,
            model(target[series[rows]], horizon=horizon, season_length=season, quantiles=quantiles),
            (len(rows), horizon),
            len(quantiles),
        )
        point[rows] += weigh_one(made.point, share[rows, number])
        spread[rows] += weigh_one(made.quantiles, share[rows, number])
    kept = target[series] if keep_history else np.empty((0, len(panel.periods)))
    scale = naive_scale(target[series], season)
    future = Future(series, np.empty(0, dtype="datetime64[D]"), point, spread, scale)
    return _Done(future, kept, classes.code[series])
