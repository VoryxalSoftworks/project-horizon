"""Backtest the models on a demand snapshot for one forecast run (04-forecasting-engine §6).

The results are tables under the run's prefix in the lake, written in this order:

1. `backtest/origin={date}/model={name}` of each rolling origin: a row per series and lag.
2. `selection_weights`: the models averaged for each series and their weights, from the rolling origins alone
   (`horizon.ml.selection`). Not in a run of a rule that takes one model per series.
3. `selection`: the model chosen for each series, or the names of those averaged.
   `rolling_errors`, for a run that has weights: what the average missed at each rolling origin and lag, per series.
4. `calibration`: each model's shift of its quantiles, from the rolling origins (`horizon.ml.calibration`).
5. The same of the holdout, its quantiles shifted. The choice and the shifts are stored by then, so the holdout
   cannot change them. `model=chosen` is the average, for a run that has weights.
6. `backtest_scores`: the scores of both windows, and the coverage and pinball loss of the holdout's quantiles.

Given an inventory snapshot, the stockouts it finds are neither scored nor trained on as recorded (#266): each origin
finds them with the demand and the balances before it. After the end of an item's sales there are none (#361):
`items_not_sold`, which profiling lists among its tables, says which items those are.

A run compared with an earlier one keeps the models of a series unless the new ones are better by a margin, and a
series with a pinned model has only that one (#402). Either is what the run averages, calibrates and scores, as if the
rule had chosen it, and `selection` says which it was (`decided_by`).

A table is finished or absent. A retry reads the finished ones and makes the others. One table per model keeps
memory at one model's rows, however many models compete.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from uuid import UUID

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml import backtest, calibration, cleansing, global_model, selection, stockouts
from horizon.ml.backtest import (
    CHOSEN,
    AnyModel,
    BacktestSettings,
    Choose,
    GlobalModel,
    Indices,
    Origin,
    RollingErrors,
    Runner,
    Scopes,
    Score,
    Vector,
)
from horizon.ml.calibration import Calibration, Residuals
from horizon.ml.classification import CLASSES, UNCLASSIFIED
from horizon.ml.cleansing import CleansingSettings
from horizon.ml.metrics import Matrix
from horizon.ml.panel import SEASON_LENGTH, Panel, PanelBuilder, Periods, complete_periods
from horizon.ml.selection import Weigh
from horizon.ml.stockouts import mark_stockouts, not_sold
from horizon.modules.forecasting.application.calendar import ahead_features, explained_periods
from horizon.modules.forecasting.application.inventory import with_balances
from horizon.modules.forecasting.application.run_tables import (
    KEYS,
    RunTables,
    keyed_table,
    read_history,
    read_run_table,
)
from horizon.modules.forecasting.domain.errors import RunInputsChanged
from horizon.modules.forecasting.domain.runs import Pin, Stability
from horizon.modules.ingestion import api as ingestion

SELECTION, CALIBRATION, SCORES = "selection", "calibration", "backtest_scores"
WEIGHTS = "selection_weights"
ROLLING_ERRORS = "rolling_errors"
logger = logging.getLogger("horizon.forecasting")

SELECTION_SCHEMA = pa.schema(
    KEYS
    + [
        pa.field("model", pa.string(), nullable=False),  # or those averaged, by name: `ets+lgbm+tsb`
        pa.field("demand_class", pa.string()),  # null for a series without one, in the history before the holdout
        pa.field("value_class", pa.string()),  # "A" or null
        pa.field("value_basis", pa.string(), nullable=False),  # value, or quantity when the snapshot has no values
        pa.field("scored_periods", pa.int64(), nullable=False),  # at the decision lag, over the rolling origins
        pa.field("demand", pa.float64(), nullable=False),
        pa.field("absolute_error", pa.float64(), nullable=False),  # of the choice
    ]
)
RULE, KEPT, PINNED = "rule", "kept", "pinned"
# Why the series has these models: the rule's choice, those of the run compared with, or pinned. Only in a run that
# compares or pins.
DECIDED_BY = pa.field("decided_by", pa.string(), nullable=False)
WEIGHTS_SCHEMA = pa.schema(  # a row per series and model averaged, in the order of the series and of the run's models
    KEYS + [pa.field("model", pa.string(), nullable=False), pa.field("weight", pa.float64(), nullable=False)]
)
ERRORS_SCHEMA = pa.schema(  # a row per series: its errors by rolling origin, then lag; null where nothing was scored
    KEYS + [pa.field("errors", pa.list_(pa.float32()), nullable=False)]
)
_SCORE_FIELDS: list[pa.Field[pa.DataType]] = [
    pa.field("window", pa.string(), nullable=False),  # rolling or holdout
    pa.field("model", pa.string(), nullable=False),  # in the holdout also "chosen"
    pa.field("scope", pa.string(), nullable=False),
    pa.field("lag_first", pa.int64(), nullable=False),
    pa.field("lag_last", pa.int64(), nullable=False),
    pa.field("series", pa.int64(), nullable=False),
    pa.field("scored_periods", pa.int64(), nullable=False),
    pa.field("unscored_periods", pa.int64(), nullable=False),
    pa.field("demand", pa.float64(), nullable=False),
    pa.field("absolute_error", pa.float64(), nullable=False),
    pa.field("wape", pa.float64()),
    pa.field("bias", pa.float64()),
    pa.field("mase", pa.float64()),
    pa.field("share_above_zero", pa.float64()),
    pa.field("coverage", pa.float64()),  # of the holdout's quantiles: the lowest to the highest
    pa.field("pinball", pa.float64()),  # of the holdout's quantiles, scaled by the demand
]
_CALIBRATION_FIELDS: list[pa.Field[pa.DataType]] = [
    pa.field("model", pa.string(), nullable=False),
    pa.field("demand_class", pa.string()),  # null for unclassified series
    pa.field("lag", pa.int32(), nullable=False),
    pa.field("quantile", pa.float64(), nullable=False),
    pa.field("shift", pa.float64(), nullable=False),  # in units of the series' MASE scale
    pa.field("cells", pa.int64(), nullable=False),  # the class's own residuals at the lag
]
CALIBRATION_SCHEMA = pa.schema(_CALIBRATION_FIELDS)
SCORES_SCHEMA = pa.schema(_SCORE_FIELDS)


def origin_schema(quantiles: Sequence[float]) -> pa.Schema:
    """The rows of one model at one origin, by series and lag. A quantile is a column: 0.1 is `p10`."""
    return pa.schema(
        KEYS
        + [
            pa.field("model", pa.string(), nullable=False),
            pa.field("origin", pa.date32(), nullable=False),  # first day of the first period forecast
            pa.field("lag", pa.int32(), nullable=False),
            pa.field("period_start", pa.date32(), nullable=False),
            pa.field("forecast", pa.float64(), nullable=False),
            *(pa.field(_quantile(q), pa.float64(), nullable=False) for q in quantiles),
            pa.field("recorded_quantity", pa.float64()),  # null when missing
            pa.field("scored", pa.bool_(), nullable=False),  # false when missing or limited by a stockout
            pa.field("mase_scale", pa.float64()),  # of the series at this origin; null when it has none
        ]
    )


@dataclass(frozen=True, slots=True)
class BacktestInputs:
    """With the models, the choice and the code's method versions, all that the results depend on."""

    snapshot_id: UUID
    as_of: date  # only periods that had ended by then are used
    window: int  # periods of history, with the holdout
    settings: BacktestSettings
    cleansing: CleansingSettings = field(default_factory=CleansingSettings)
    inventory_snapshot_id: UUID | None = None  # its balances find stockouts the demand does not mark
    stability: Stability | None = None  # the run whose models a series keeps; with `weigh` only, as are the pins
    pins: tuple[Pin, ...] = ()

    def as_json(self, models: Sequence[str], choose: Choose | Weigh) -> bytes:
        methods = {
            "backtest": backtest.METHOD,
            "calibration": calibration.METHOD,
            "cleansing": cleansing.METHOD,
            "global_model": global_model.METHOD,
        }
        fields = asdict(self)
        if fields["inventory_snapshot_id"] is None:  # the inputs of a run without inventory stay as they were
            del fields["inventory_snapshot_id"]
        else:
            methods["stockouts"] = stockouts.METHOD
        for name in ("stability", "pins"):  # nor do the inputs of a run without them change
            if not fields[name]:
                del fields[name]
        if choose is selection.choose_top_k:
            methods["selection"] = selection.METHOD
        body = {**fields, "methods": methods, "models": list(models), "choose": rule_name(choose)}
        return json.dumps(body, default=str, sort_keys=True).encode()


async def backtest_series(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    run_id: UUID,
    inputs: BacktestInputs,
    *,
    models: Mapping[str, AnyModel] | None = None,
    choose: Choose = backtest.choose_benchmark,
    weigh: Weigh | None = None,
    runner: Runner = map,
) -> list[str]:
    """Backtest seasonal naive and `models`, choose one per series with `choose`, and score the choice on the
    holdout; returns the names of the backtest's tables, in the order written. Repeating it for the same run
    changes nothing. Raises `RunInputsChanged` for other inputs.

    With `weigh`, a series gets the average of the models that rule gives a weight, and `choose` is not used. Only then
    may `inputs` have a run to compare with or pins.

    `runner` says where the parts of the series are computed, one by one by default; it does not change the
    results."""
    settings = inputs.settings
    if weigh is None and (inputs.stability or inputs.pins):
        raise ValueError("a rule that takes one model per series neither compares runs nor has pinned models")
    cuts = settings.rolling_cuts(inputs.window)  # raises when the window is too short, before any work
    zoo = backtest.with_benchmark(models or {})
    tables = RunTables(TenantLake(storage, context), run_id, inputs.as_json(tuple(zoo), weigh or choose))
    snapshot = await ingestion.get_snapshot(unit_of_work, context, inputs.snapshot_id)
    grain, holdout = snapshot.grain, inputs.window - settings.horizon
    periods = complete_periods(grain.bucket, inputs.as_of, inputs.window)
    written = [_origin_name(periods[cut], model) for cut in cuts for model in zoo]
    published = tuple(zoo) if weigh is None else (*zoo, CHOSEN)  # what is calibrated and scored on the holdout
    if weigh is not None:
        written.append(WEIGHTS)
    written.append(SELECTION)
    if weigh is not None:
        written.append(ROLLING_ERRORS)
    written += [CALIBRATION, *(_origin_name(periods[holdout], model) for model in published), SCORES]
    if await tables.finished(SCORES) is not None:
        if weigh is not None and await tables.finished(ROLLING_ERRORS) is None:
            written.remove(ROLLING_ERRORS)  # backtested before #401: the run goes on without
        return written

    builder = PanelBuilder(grain, as_of=inputs.as_of, window=inputs.window)
    last_season = periods[max(holdout - SEASON_LENGTH[grain.bucket], 0) : holdout]
    totals = _SeriesTotals(sorted(grain.keys), last_season)
    await read_history(storage, context, snapshot, builder, also=totals.add)
    panel = await asyncio.to_thread(builder.build)
    if inputs.cleansing.respect_events:  # each origin keeps the peaks known events explain (#231)
        panel = panel.with_explained((await explained_periods(storage, context, run_id, panel)).mask)
    if any(isinstance(model, GlobalModel) for model in zoo.values()):  # the calendar of every origin (#27)
        panel = panel.with_ahead(await ahead_features(storage, context, run_id, panel, 0))

    if inputs.inventory_snapshot_id is not None:
        panel, ended = await with_balances(
            unit_of_work,
            storage,
            context,
            run_id,
            panel,
            inventory_snapshot_id=inputs.inventory_snapshot_id,
            as_of=inputs.as_of,
        )

    async def with_end_of_sales(history: Panel) -> Panel:
        """`history` with the periods after the end of sales. An end that master data does not date is deduced from
        the balances of `history`, so the holdout's cannot change what chooses and calibrates."""
        if history.stock is None:
            return history
        return history.with_not_sold(await asyncio.to_thread(not_sold, history, ended))

    async def marked(history: Panel) -> Panel:
        """`history` with the stockouts found over all of its periods, which says what is scored."""
        if history.stock is None:
            return history
        return (await asyncio.to_thread(mark_stockouts, history, inputs.cleansing))[0]

    async def origin_at(
        history: Panel, judged: Panel, cut: int, shifts: Calibration | None = None, weights: Matrix | None = None
    ) -> Origin:
        """The origin, with its quantiles when `shifts` is given: shifted before they are stored. Without, the
        quantiles stay in the lake: the rolling scores do not need them. With `weights`, the average comes last."""
        forecasts = tuple(zoo) if weights is None else (*zoo, CHOSEN)
        names = {model: _origin_name(history.periods[cut], model) for model in forecasts}
        points: dict[str, Matrix] = {}
        spreads: dict[str, npt.NDArray[np.float64]] = {}
        scale: Vector = np.empty(0)
        series = await asyncio.to_thread(backtest.known_series, history, cut)
        for model, name in names.items():
            if (table := await tables.finished(name)) is not None:
                points[model], spreads[model], scale = await asyncio.to_thread(
                    _stored, table, len(series), settings.horizon, settings.quantiles
                )
        done = set(points)
        # The average is of the quantiles before their shift, and only the shifted are stored: it needs every model.
        again = weights is not None and CHOSEN not in done
        missing = {model: zoo[model] for model in zoo if again or model not in done}
        if missing:
            made = await asyncio.to_thread(
                backtest.forecast_origin, history, cut, settings, missing, inputs.cleansing, runner, judged
            )
            if weights is not None and again:
                share = weights[series]
                average = selection.blend(made.point, share), selection.blend(made.quantiles, share)
                made = backtest.with_forecast(made, *average)
            if shifts is not None:
                made = _shifted(made, shifts, scopes.demand_class)
            for number, model in enumerate(made.models):
                if model not in done:
                    await tables.write(names[model], await asyncio.to_thread(_table, made, number, history, settings))
                points[model], spreads[model] = made.point[number], made.quantiles[number]
            scale = made.scale
        recorded, scored = backtest.outcomes(judged, cut, settings.horizon, series)
        point = np.stack([points[model] for model in forecasts])
        spread = (
            np.stack([spreads[model] for model in forecasts]) if shifts is not None else np.empty((*point.shape, 0))
        )
        return Origin(cut, forecasts, series, point, spread, recorded, scored, scale)

    known = await with_end_of_sales(backtest.before_holdout(panel, settings))
    panel = await with_end_of_sales(panel)
    value, basis, unit_value = await asyncio.to_thread(totals.by_series, panel.series)
    judged = await marked(known)  # without the holdout, which cannot change what chooses and calibrates
    scopes = await asyncio.to_thread(backtest.scopes_of, judged, value, unit_value)
    rolling = [await origin_at(known, judged, cut) for cut in cuts]
    errors = await asyncio.to_thread(backtest.rolling_errors, known, rolling, scopes, settings)
    choice: Indices | None = None
    weights: Matrix | None = None
    without: list[Matrix] = []  # for each rolling origin, the weights learned from the others
    if weigh is not None:
        without = await asyncio.to_thread(selection.weights_without, known, rolling, scopes, settings, weigh)
        held: _Held | None = None
        if inputs.stability is not None or inputs.pins:
            before = None
            if inputs.stability is not None:
                before = await _weights_before(
                    storage, context, inputs.stability.previous_run, panel.series, tuple(zoo)
                )
            held = await asyncio.to_thread(_decide, inputs, before, without, rolling, panel.series, tuple(zoo))
            without = [held.over(learned) for learned in without]
        if (chosen := await tables.finished(SELECTION)) is not None:
            weights = weights_of(await read_run_table(storage, context, run_id, WEIGHTS), chosen, tuple(zoo))
        else:
            weights = await asyncio.to_thread(weigh, errors)
            weights = selection.check_weights(weights if held is None else held.over(weights), errors)
            names = selection.members(weights, errors.models)
            missed = await asyncio.to_thread(selection.average_error, rolling, without, panel.series.num_rows, settings)
            weighed = await asyncio.to_thread(_weights_table, panel, weights, errors.models)
            if (stored_weights := await tables.finished(WEIGHTS)) is None:
                await tables.write(WEIGHTS, weighed)
            elif not stored_weights.equals(weighed):  # a run may have stopped between the two tables
                raise RunInputsChanged("the run's weights are not those its backtest gives")
            table = await asyncio.to_thread(_selection, panel, errors, names, missed, basis, held)
            await tables.write(SELECTION, table)
        if await tables.finished(ROLLING_ERRORS) is None:
            missed_by = await asyncio.to_thread(selection.errors_by_series, rolling, without, panel.series.num_rows)
            await tables.write(ROLLING_ERRORS, errors_table(panel.series, missed_by))
    elif (chosen := await tables.finished(SELECTION)) is not None:
        choice = _choice(chosen, errors)
    else:
        choice = backtest.check_choice(await asyncio.to_thread(choose, errors), errors)
        await tables.write(SELECTION, await asyncio.to_thread(_chosen_one, panel, errors, choice, basis))

    if (stored := await tables.finished(CALIBRATION)) is not None:
        shifts = calibration_of(stored, published, settings)
    else:
        each = []  # one model at a time: memory holds the quantiles and residuals of one, and the average's
        averages: dict[int, npt.NDArray[np.float64]] = {}
        for model in published:
            found = []
            for number, origin in enumerate(rolling):
                if model == CHOSEN:
                    spread = averages.pop(number)
                else:
                    table = await read_run_table(
                        storage, context, run_id, _origin_name(known.periods[origin.cut], model)
                    )
                    _, spread, _ = await asyncio.to_thread(
                        _stored, table, len(origin.series), settings.horizon, settings.quantiles
                    )
                    if without:
                        share = without[number][origin.series, origin.models.index(model)]
                        averages[number] = averages.get(number, 0.0) + selection.weigh_one(spread, share)
                found.append(await asyncio.to_thread(_residuals, origin, spread, scopes.demand_class))
            each.append(
                await asyncio.to_thread(calibration.fit, (model,), [found], settings.quantiles, settings.horizon)
            )
        shifts = calibration.combine(each)
        await tables.write(CALIBRATION, await asyncio.to_thread(_calibration_table, shifts))

    # From here on nothing is chosen or calibrated.
    final = await origin_at(panel, await marked(panel), holdout, shifts, weights)
    scores = await asyncio.to_thread(_scores, rolling, final, scopes, settings, choice)
    await tables.write(SCORES, scores)
    logger.info(
        "models backtested",
        extra={
            "run_id": str(run_id),
            "snapshot_id": str(inputs.snapshot_id),
            "series": panel.series.num_rows,
            "origins": len(rolling) + 1,
            "models": len(zoo),
        },
    )
    return written


def _origin_name(origin: object, model: str) -> str:
    return f"backtest/origin={origin}/model={model}"


async def read_backtest(
    storage: ObjectStorage, context: TenantContext, run_id: UUID, origin: date, model: str
) -> pa.Table:
    return await read_run_table(storage, context, run_id, f"backtest/origin={origin}/model={model}")


async def read_selection(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    return await read_run_table(storage, context, run_id, SELECTION)


async def read_selection_weights(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    return await read_run_table(storage, context, run_id, WEIGHTS)


async def read_backtest_scores(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    return await read_run_table(storage, context, run_id, SCORES)


class _SeriesTotals:
    """The recorded value and quantity of each series over some periods."""

    def __init__(self, keys: Sequence[str], periods: Periods) -> None:
        self._keys = list(keys)
        self._first, self._last = (pa.scalar(date.fromisoformat(str(day))) for day in (periods[0], periods[-1]))
        self._parts: list[pa.Table] = []

    def add(self, rows: pa.Table) -> None:
        day = rows.column("period_start")
        inside = rows.filter(pc.and_(pc.greater_equal(day, self._first), pc.less_equal(day, self._last)))
        if inside.num_rows:
            self._parts.append(self._sum(inside.select([*self._keys, "value", "quantity"])))

    def by_series(self, series: pa.Table) -> tuple[Vector, str, Vector | None]:
        """What each of `series` was worth, by which column (the quantity if no row has a value), and what one unit of
        it was worth: 0 where that is unknown, None by quantity."""
        worth: Vector = np.zeros(series.num_rows)
        if not self._parts:
            return worth, "value", None
        totals = self._sum(pa.concat_tables(self._parts))
        basis = "quantity" if totals.column("value").null_count == totals.num_rows else "value"
        numbered = series.append_column("__row", pa.array(np.arange(series.num_rows)))
        found = numbered.join(totals, keys=self._keys, join_type="inner")
        rows = found.column("__row").to_numpy()
        worth[rows] = np.nan_to_num(found.column(basis).to_numpy())  # a null is NaN
        if basis == "quantity":
            return worth, basis, None
        quantity: Vector = np.zeros(series.num_rows)
        quantity[rows] = np.nan_to_num(found.column("quantity").to_numpy())
        sold = (quantity > 0) & (worth > 0)
        return worth, basis, np.divide(worth, quantity, out=np.zeros_like(worth), where=sold)

    def _sum(self, rows: pa.Table) -> pa.Table:
        # On one thread: the order of a sum of floats changes its last bits, and a run must give the same result.
        summed = rows.group_by(self._keys, use_threads=False).aggregate([("value", "sum"), ("quantity", "sum")])
        return summed.select([*self._keys, "value_sum", "quantity_sum"]).rename_columns(
            [*self._keys, "value", "quantity"]
        )


def _quantile(quantile: float) -> str:
    return f"p{100 * quantile:g}"


def rule_name(choose: Choose | Weigh) -> str:
    """What names the rule in a run's inputs. Two rules must not share a name, so a lambda, a function inside
    another or a `partial` is refused: what makes it different would not be in the name."""
    name = getattr(choose, "__qualname__", "<unnamed>")
    if "<" in name:
        raise ValueError("a choice rule is a function of a module, so that its name says which one it is")
    return f"{choose.__module__}.{name}"


def _table(origin: Origin, number: int, panel: Panel, settings: BacktestSettings) -> pa.Table:
    """The rows of the model at position `number`. Their order, by series and lag, is part of the format."""
    count, lags = origin.recorded.shape
    rows = count * lags
    periods = panel.periods[origin.cut : origin.cut + lags]
    columns: dict[str, object] = {
        "model": pa.repeat(origin.models[number], rows),
        "origin": pa.array(np.repeat(periods[:1], rows)),
        "lag": np.tile(np.arange(1, lags + 1, dtype=np.int32), count),
        "period_start": pa.array(np.tile(periods, count)),
        "forecast": origin.point[number].reshape(-1),
        "recorded_quantity": pa.array(origin.recorded.reshape(-1), from_pandas=True),
        "scored": origin.scored.reshape(-1),
        "mase_scale": pa.array(np.repeat(origin.scale, lags), from_pandas=True),
    }
    for position, quantile in enumerate(settings.quantiles):
        columns[_quantile(quantile)] = origin.quantiles[number, ..., position].reshape(-1)
    return keyed_table(panel.series.take(np.repeat(origin.series, lags)), columns, origin_schema(settings.quantiles))


def _stored(
    table: pa.Table, series: int, lags: int, quantiles: Sequence[float]
) -> tuple[Matrix, npt.NDArray[np.float64], Vector]:
    """The forecasts (series, lag), quantiles (series, lag, quantile) and MASE scales (series,) that `_table`
    stored."""
    point = table.column("forecast").to_numpy().reshape(series, lags)
    spread = np.stack([table.column(_quantile(q)).to_numpy().reshape(series, lags) for q in quantiles], axis=2)
    scale = np.asarray(table.column("mase_scale").to_numpy(zero_copy_only=False), dtype=np.float64)
    return point, spread, scale.reshape(series, lags)[:, 0]


def _residuals(origin: Origin, spread: npt.NDArray[np.float64], demand_class: npt.NDArray[np.int8]) -> Residuals:
    """The residuals of the quantiles `spread` (series, lag, quantile) at a rolling origin."""
    return calibration.residuals(spread, origin.recorded, origin.scored, origin.scale, demand_class[origin.series])


def _shifted(origin: Origin, shifts: Calibration, demand_class: npt.NDArray[np.int8]) -> Origin:
    """`origin` with the quantiles of each model shifted by its calibration."""
    spread = np.stack(
        [
            shifts.apply(
                np.full(len(origin.series), shifts.models.index(model), dtype=np.int64),
                demand_class[origin.series],
                origin.quantiles[number],
                origin.scale,
            )
            for number, model in enumerate(origin.models)
        ]
    )
    return replace(origin, quantiles=spread)


_CLASS_NAMES = np.array([*CLASSES, None], dtype=object)  # by class code; the last is unclassified


def _calibration_table(shifts: Calibration) -> pa.Table:
    models, codes, lags, quantiles = shifts.shift.shape
    grid = np.indices((models, codes, lags, quantiles)).reshape(4, -1)
    return pa.table(
        {
            "model": pa.array(np.array(shifts.models, dtype=object)[grid[0]], pa.string()),
            "demand_class": pa.array(_CLASS_NAMES[grid[1]], pa.string()),
            "lag": pa.array(grid[2] + 1, pa.int32()),
            "quantile": pa.array(np.array(shifts.quantiles)[grid[3]], pa.float64()),
            "shift": pa.array(shifts.shift.reshape(-1), pa.float64()),
            "cells": pa.array(shifts.cells[grid[0], grid[1], grid[2]], pa.int64()),
        },
        schema=CALIBRATION_SCHEMA,
    )


def calibration_of(table: pa.Table, models: Sequence[str], settings: BacktestSettings) -> Calibration:
    """The calibration that `_calibration_table` stored. Raises `RunInputsChanged` when it is of other models,
    quantiles or lags."""
    shape = (len(models), calibration.CLASS_CODES, settings.horizon, len(settings.quantiles))
    if table.num_rows != int(np.prod(shape)):
        raise RunInputsChanged("the run's calibration is of other models, quantiles or lags")
    stored_models = tuple(dict.fromkeys(table.column("model").to_pylist()))
    stored_quantiles = tuple(dict.fromkeys(table.column("quantile").to_pylist()))
    if stored_models != tuple(models) or stored_quantiles != tuple(settings.quantiles):
        raise RunInputsChanged("the run's calibration is of other models, quantiles or lags")
    shift = np.asarray(table.column("shift").to_numpy()).reshape(shape)
    cells = np.asarray(table.column("cells").to_numpy()).reshape(shape)[..., 0]
    return Calibration(tuple(models), tuple(settings.quantiles), shift, cells)


async def read_calibration(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    return await read_run_table(storage, context, run_id, CALIBRATION)


def _chosen_one(panel: Panel, errors: RollingErrors, choice: Indices, basis: str) -> pa.Table:
    names = [errors.models[number] for number in choice]
    return _selection(panel, errors, names, errors.absolute_error[np.arange(len(choice)), choice], basis)


def _selection(
    panel: Panel,
    errors: RollingErrors,
    names: Sequence[str],
    missed: Vector,
    basis: str,
    held: _Held | None = None,
) -> pa.Table:
    classes = np.array([*CLASSES, *[None] * len(UNCLASSIFIED)], dtype=object)
    columns: dict[str, object] = {
        "model": pa.array(names, pa.string()),
        "demand_class": classes[errors.scopes.demand_class],
        "value_class": np.where(errors.scopes.value_a, "A", None),  # type: ignore[call-overload]
        "value_basis": pa.repeat(basis, len(names)),
        "scored_periods": errors.scored,
        "demand": errors.demand,
        "absolute_error": missed,
    }
    if held is None:
        return keyed_table(panel.series, columns, SELECTION_SCHEMA)
    columns[DECIDED_BY.name] = pa.array(held.decided_by, pa.string())
    return keyed_table(panel.series, columns, SELECTION_SCHEMA.append(DECIDED_BY))


@dataclass(frozen=True, slots=True)
class _Held:
    """The series that do not take the rule's choice."""

    weights: Matrix  # (series, model): zeros for a series that takes it
    decided_by: npt.NDArray[np.object_]  # (series,): RULE, KEPT or PINNED

    def over(self, learned: Matrix) -> Matrix:
        """`learned`, the rule's weights, with those of the series that do not take them."""
        return np.where(self.weights.any(axis=1)[:, None], self.weights, learned)


def _decide(
    inputs: BacktestInputs,
    before: Matrix | None,
    without: Sequence[Matrix],
    rolling: Sequence[Origin],
    series: pa.Table,
    models: Sequence[str],
) -> _Held:
    """What decides each series: a pin, else the weights `before` (series, model) of the run compared with, unless the
    rule's are better by the margin. From the rolling origins alone."""
    weights = np.zeros((series.num_rows, len(models)))
    decided_by = np.full(series.num_rows, RULE, dtype=object)
    if inputs.stability is not None and before is not None:
        kept = selection.keeps(before, without, rolling, inputs.settings, inputs.stability.margin)
        weights[kept], decided_by[kept] = before[kept], KEPT
    pin = selection.pin_of(series, [one.codes for one in inputs.pins])
    pinned = np.flatnonzero(pin >= 0)
    if pinned.size:
        position = np.array([models.index(one.model) for one in inputs.pins], dtype=np.int64)
        weights[pinned] = selection.one_model(position[pin[pinned]], len(models))
        decided_by[pinned] = PINNED
    return _Held(weights, decided_by)


async def _weights_before(
    storage: ObjectStorage, context: TenantContext, run_id: UUID, series: pa.Table, models: Sequence[str]
) -> Matrix:
    """The weights (series, model) that the run `run_id` gave to `series`. Zeros for a series it does not have, and for
    one with a model that is not among `models` any more."""
    chosen = await read_selection(storage, context, run_id)
    lake = TenantLake(storage, context)
    if await lake.has_table(lake.layout.forecast_run_table(run_id, WEIGHTS)):
        table = await read_selection_weights(storage, context, run_id)
        names = [str(name) for name in pc.unique(table.column("model")).to_pylist()]
        theirs = weights_of(table, chosen, names)
    else:  # one model per series
        names = [str(name) for name in pc.unique(chosen.column("model")).to_pylist()]
        position = pc.index_in(chosen.column("model"), value_set=pa.array(names, pa.string()))
        theirs = selection.one_model(np.asarray(position, dtype=np.int64), len(names))
    here = [k for k, name in enumerate(names) if name in models]
    complete = np.isclose(theirs[:, here].sum(axis=1), 1.0, rtol=0, atol=1e-9)
    found = np.zeros((series.num_rows, len(models)))
    keys = series.column_names
    mine = series.append_column("__mine", pa.array(np.arange(series.num_rows)))
    other = chosen.select(keys).cast(series.schema).append_column("__theirs", pa.array(np.arange(chosen.num_rows)))
    both = mine.join(other.filter(pa.array(complete)), keys=keys, join_type="inner")
    rows, columns = both.column("__mine").to_numpy(), [models.index(names[k]) for k in here]
    found[np.ix_(rows, columns)] = theirs[np.ix_(both.column("__theirs").to_numpy(), here)]
    return found


def errors_table(series: pa.Table, errors: Matrix) -> pa.Table:
    """`errors` (series, origins × lags), a row per series. In 32 bits: a forecast's error needs no more, and a run
    keeps this for every series. NaN is stored as null, which a sum over a group skips."""
    offsets = np.arange(len(errors) + 1, dtype=np.int32) * errors.shape[1]
    values = pa.array(errors.astype(np.float32).reshape(-1), from_pandas=True)
    return keyed_table(series, {"errors": pa.ListArray.from_arrays(pa.array(offsets), values)}, ERRORS_SCHEMA)


def errors_of(table: pa.Table) -> Matrix:
    """The errors (series, origins × lags) that `errors_table` stored, NaN where null."""
    values = pc.list_flatten(table.column("errors"))
    found: Matrix = np.asarray(values.to_numpy(zero_copy_only=False), dtype=np.float64).reshape(table.num_rows, -1)
    return found


def _weights_table(panel: Panel, weights: Matrix, models: Sequence[str]) -> pa.Table:
    rows, numbers = np.nonzero(weights)  # by series, then in the order of the models
    columns: dict[str, object] = {
        "model": pa.array(np.array(models, dtype=object)[numbers], pa.string()),
        "weight": weights[rows, numbers],
    }
    return keyed_table(panel.series.take(rows), columns, WEIGHTS_SCHEMA)


def weights_of(table: pa.Table, chosen: pa.Table, models: Sequence[str]) -> Matrix:
    """The weights (series, model) that `_weights_table` stored, for the series of the run's selection `chosen`. Raises
    `RunInputsChanged` when the two tables or the models do not go together."""
    averaged = np.asarray(pc.count_substring(chosen.column("model"), "+")) + 1
    rows = np.repeat(np.arange(chosen.num_rows), averaged)
    keys = [name for name in table.column_names if name not in {"model", "weight"}]
    position = pc.index_in(table.column("model"), value_set=pa.array(models, pa.string()))
    if (
        len(rows) != table.num_rows
        or position.null_count
        or not chosen.select(keys).take(rows).equals(table.select(keys))
    ):
        raise RunInputsChanged("the run's weights are of other series or models")
    weights = np.zeros((chosen.num_rows, len(models)))
    weights[rows, np.asarray(position, dtype=np.int64)] = np.asarray(table.column("weight"))
    if selection.members(weights, models) != chosen.column("model").to_pylist():
        raise RunInputsChanged("the run's weights are of other models than its selection")
    return weights


async def read_weights(
    storage: ObjectStorage, context: TenantContext, run_id: UUID, chosen: pa.Table, models: Sequence[str]
) -> Matrix | None:
    """The weights of the run's models, or None for a run whose rule takes one model per series."""
    lake = TenantLake(storage, context)
    if not await lake.has_table(lake.layout.forecast_run_table(run_id, WEIGHTS)):
        return None
    return weights_of(await read_selection_weights(storage, context, run_id), chosen, models)


def _choice(selection: pa.Table, errors: RollingErrors) -> Indices:
    position = pc.index_in(selection.column("model"), value_set=pa.array(errors.models, pa.string()))
    return backtest.check_choice(np.asarray(position, dtype=np.int64), errors)


def _scores(
    rolling: Sequence[Origin], final: Origin, scopes: Scopes, settings: BacktestSettings, choice: Indices | None
) -> pa.Table:
    scores = [
        *backtest.score_window("rolling", rolling, scopes, settings),
        *backtest.score_window("holdout", [final], scopes, settings, choice),
    ]
    return pa.Table.from_pylist([_score_row(score) for score in scores], schema=SCORES_SCHEMA)


def _score_row(score: Score) -> dict[str, object]:
    row = asdict(score)
    row["lag_first"], row["lag_last"] = row.pop("lags")
    return row
