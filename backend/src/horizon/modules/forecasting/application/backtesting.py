"""Backtest the models on a demand snapshot for one forecast run (04-forecasting-engine §6).

The results are tables under the run's prefix in the lake, written in this order:

1. `backtest/origin={date}/model={name}` of each rolling origin: a row per series and lag.
2. `selection`: the model chosen for each series, from the rolling origins alone.
4. `calibration`: each model's shift of its quantiles, from the rolling origins (`horizon.ml.calibration`).
5. The same of the holdout, its quantiles shifted. The choice and the shifts are stored by then, so the holdout
   cannot change them.
6. `backtest_scores`: the scores of both windows, and the coverage and pinball loss of the holdout's quantiles.

Given an inventory snapshot, the stockouts it finds are neither scored nor trained on as recorded (#266): each origin
finds them with the demand and the balances before it. After the end of an item's sales there are none (#361):
`items_not_sold`, which profiling lists among its tables, says which items those are.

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
from horizon.ml import backtest, calibration, cleansing, global_model, stockouts
from horizon.ml.backtest import (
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
from horizon.ml.stockouts import StockBuilder, mark_stockouts, not_sold
from horizon.modules.forecasting.application.calendar import ahead_features, explained_periods
from horizon.modules.forecasting.application.items_not_sold import items_not_sold
from horizon.modules.forecasting.application.run_tables import (
    KEYS,
    RunTables,
    keyed_table,
    read_history,
    read_inventory,
    read_run_table,
)
from horizon.modules.forecasting.domain.errors import RunInputsChanged
from horizon.modules.ingestion import api as ingestion

SELECTION, CALIBRATION, SCORES = "selection", "calibration", "backtest_scores"
logger = logging.getLogger("horizon.forecasting")

SELECTION_SCHEMA = pa.schema(
    KEYS
    + [
        pa.field("model", pa.string(), nullable=False),
        pa.field("demand_class", pa.string()),  # null for a series without one, in the history before the holdout
        pa.field("value_class", pa.string()),  # "A" or null
        pa.field("value_basis", pa.string(), nullable=False),  # value, or quantity when the snapshot has no values
        pa.field("scored_periods", pa.int64(), nullable=False),  # at the decision lag, over the rolling origins
        pa.field("demand", pa.float64(), nullable=False),
        pa.field("absolute_error", pa.float64(), nullable=False),  # of the chosen model
    ]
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

    def as_json(self, models: Sequence[str], choose: Choose) -> bytes:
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
    runner: Runner = map,
) -> list[str]:
    """Backtest seasonal naive and `models`, choose one per series with `choose`, and score the choice on the
    holdout; returns the names of the run's tables it made, in the order written. Repeating it for the same run
    changes nothing. Raises `RunInputsChanged` for other inputs.

    `runner` says where the parts of the series are computed, one by one by default; it does not change the
    results."""
    settings = inputs.settings
    cuts = settings.rolling_cuts(inputs.window)  # raises when the window is too short, before any work
    zoo = backtest.with_benchmark(models or {})
    tables = RunTables(TenantLake(storage, context), run_id, inputs.as_json(tuple(zoo), choose))
    snapshot = await ingestion.get_snapshot(unit_of_work, context, inputs.snapshot_id)
    grain, holdout = snapshot.grain, inputs.window - settings.horizon
    periods = complete_periods(grain.bucket, inputs.as_of, inputs.window)
    written = [_origin_name(periods[cut], model) for cut in cuts for model in zoo]
    written += [SELECTION, CALIBRATION, *(_origin_name(periods[holdout], model) for model in zoo), SCORES]
    if await tables.finished(SCORES) is not None:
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
        inventory = await ingestion.get_inventory_snapshot(unit_of_work, context, inputs.inventory_snapshot_id)
        stock = StockBuilder(panel)
        await read_inventory(storage, context, inventory, stock)
        ended = await items_not_sold(unit_of_work, storage, context, run_id, inputs.as_of)
        panel = panel.with_stock(stock.build())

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

    async def origin_at(history: Panel, judged: Panel, cut: int, shifts: Calibration | None = None) -> Origin:
        """The origin, with its quantiles when `shifts` is given: shifted before they are stored. Without, the
        quantiles stay in the lake: the rolling scores do not need them."""
        names = {model: _origin_name(history.periods[cut], model) for model in zoo}
        points: dict[str, Matrix] = {}
        spreads: dict[str, npt.NDArray[np.float64]] = {}
        scale: Vector = np.empty(0)
        series = await asyncio.to_thread(backtest.known_series, history, cut)
        for model, name in names.items():
            if (table := await tables.finished(name)) is not None:
                points[model], spreads[model], scale = await asyncio.to_thread(
                    _stored, table, len(series), settings.horizon, settings.quantiles
                )
        missing = {model: zoo[model] for model in zoo if model not in points}
        if missing:
            made = await asyncio.to_thread(
                backtest.forecast_origin, history, cut, settings, missing, inputs.cleansing, runner, judged
            )
            if shifts is not None:
                made = _shifted(made, shifts, scopes.demand_class)
            for number, model in enumerate(missing):
                await tables.write(names[model], await asyncio.to_thread(_table, made, number, history, settings))
                points[model], spreads[model] = made.point[number], made.quantiles[number]
            scale = made.scale
        recorded, scored = backtest.outcomes(judged, cut, settings.horizon, series)
        point = np.stack([points[model] for model in zoo])
        spread = np.stack([spreads[model] for model in zoo]) if shifts is not None else np.empty((*point.shape, 0))
        return Origin(cut, tuple(zoo), series, point, spread, recorded, scored, scale)

    known = await with_end_of_sales(backtest.before_holdout(panel, settings))
    panel = await with_end_of_sales(panel)
    value, basis = await asyncio.to_thread(totals.by_series, panel.series)
    judged = await marked(known)  # without the holdout, which cannot change what chooses and calibrates
    scopes = await asyncio.to_thread(backtest.scopes_of, judged, value)
    rolling = [await origin_at(known, judged, cut) for cut in cuts]
    errors = await asyncio.to_thread(backtest.rolling_errors, known, rolling, scopes, settings)
    if (chosen := await tables.finished(SELECTION)) is not None:
        choice = _choice(chosen, errors)
    else:
        choice = backtest.check_choice(await asyncio.to_thread(choose, errors), errors)
        await tables.write(SELECTION, await asyncio.to_thread(_selection, panel, errors, choice, basis))

    if (stored := await tables.finished(CALIBRATION)) is not None:
        shifts = calibration_of(stored, tuple(zoo), settings)
    else:
        each = []  # one model at a time: memory holds the residuals of one
        for model in zoo:
            found = [
                await asyncio.to_thread(_residuals, table, judged, cut, settings, scopes.demand_class)
                for cut in cuts
                if (table := await tables.finished(_origin_name(known.periods[cut], model))) is not None
            ]
            each.append(
                await asyncio.to_thread(calibration.fit, (model,), [found], settings.quantiles, settings.horizon)
            )
        shifts = calibration.combine(each)
        await tables.write(CALIBRATION, await asyncio.to_thread(_calibration_table, shifts))

    final = await origin_at(panel, await marked(panel), holdout, shifts)  # from here on nothing is chosen or calibrated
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

    def by_series(self, series: pa.Table) -> tuple[Vector, str]:
        """What each of `series` was worth, and by which column: the quantity if no row has a value."""
        worth: Vector = np.zeros(series.num_rows)
        if not self._parts:
            return worth, "value"
        totals = self._sum(pa.concat_tables(self._parts))
        basis = "quantity" if totals.column("value").null_count == totals.num_rows else "value"
        numbered = series.append_column("__row", pa.array(np.arange(series.num_rows)))
        found = numbered.join(totals, keys=self._keys, join_type="inner")
        worth[found.column("__row").to_numpy()] = np.nan_to_num(found.column(basis).to_numpy())  # a null is NaN
        return worth, basis

    def _sum(self, rows: pa.Table) -> pa.Table:
        # On one thread: the order of a sum of floats changes its last bits, and a run must give the same result.
        summed = rows.group_by(self._keys, use_threads=False).aggregate([("value", "sum"), ("quantity", "sum")])
        return summed.select([*self._keys, "value_sum", "quantity_sum"]).rename_columns(
            [*self._keys, "value", "quantity"]
        )


def _quantile(quantile: float) -> str:
    return f"p{100 * quantile:g}"


def rule_name(choose: Choose) -> str:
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


def _residuals(
    table: pa.Table, panel: Panel, cut: int, settings: BacktestSettings, demand_class: npt.NDArray[np.int8]
) -> Residuals:
    """The residuals of a rolling origin's stored table."""
    series = backtest.known_series(panel, cut)
    _, spread, scale = _stored(table, len(series), settings.horizon, settings.quantiles)
    recorded, scored = backtest.outcomes(panel, cut, settings.horizon, series)
    return calibration.residuals(spread, recorded, scored, scale, demand_class[series])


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


def _selection(panel: Panel, errors: RollingErrors, choice: Indices, basis: str) -> pa.Table:
    classes = np.array([*CLASSES, *[None] * len(UNCLASSIFIED)], dtype=object)
    columns: dict[str, object] = {
        "model": np.array(errors.models, dtype=object)[choice],
        "demand_class": classes[errors.scopes.demand_class],
        "value_class": np.where(errors.scopes.value_a, "A", None),  # type: ignore[call-overload]
        "value_basis": pa.repeat(basis, len(choice)),
        "scored_periods": errors.scored,
        "demand": errors.demand,
        "absolute_error": errors.absolute_error[np.arange(len(choice)), choice],
    }
    return keyed_table(panel.series, columns, SELECTION_SCHEMA)


def _choice(selection: pa.Table, errors: RollingErrors) -> Indices:
    position = pc.index_in(selection.column("model"), value_set=pa.array(errors.models, pa.string()))
    return backtest.check_choice(np.asarray(position, dtype=np.int64), errors)


def _scores(
    rolling: Sequence[Origin], final: Origin, scopes: Scopes, settings: BacktestSettings, choice: Indices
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
