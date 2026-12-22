"""Backtest the models on a demand snapshot for one forecast run (04-forecasting-engine §6).

The results are tables under the run's prefix in the lake, written in this order:

1. `backtest/origin={date}/model={name}` of each rolling origin: a row per series and lag.
2. `selection`: the model chosen for each series, from the rolling origins alone.
3. The same of the holdout. The choice is stored by then, so the holdout cannot change it.
4. `backtest_scores`: the scores of both windows.

A table is finished or absent. A retry reads the finished ones and makes the others. One table per model keeps
memory at one model's rows, however many models compete.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from uuid import UUID

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml import backtest, cleansing
from horizon.ml.backtest import (
    BacktestSettings,
    Choose,
    Indices,
    Model,
    Origin,
    RollingErrors,
    Runner,
    Scopes,
    Score,
    Vector,
)
from horizon.ml.classification import CLASSES, UNCLASSIFIED
from horizon.ml.cleansing import CleansingSettings
from horizon.ml.metrics import Matrix
from horizon.ml.panel import SEASON_LENGTH, Panel, PanelBuilder, Periods, complete_periods
from horizon.modules.forecasting.application.calendar import explained_periods
from horizon.modules.forecasting.application.run_tables import (
    KEYS,
    RunTables,
    keyed_table,
    read_history,
    read_run_table,
)
from horizon.modules.ingestion import api as ingestion

SELECTION, SCORES = "selection", "backtest_scores"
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
]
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

    def as_json(self, models: Sequence[str], choose: Choose) -> bytes:
        methods = {"backtest": backtest.METHOD, "cleansing": cleansing.METHOD}
        body = {**asdict(self), "methods": methods, "models": list(models), "choose": rule_name(choose)}
        return json.dumps(body, default=str, sort_keys=True).encode()


async def backtest_series(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    run_id: UUID,
    inputs: BacktestInputs,
    *,
    models: Mapping[str, Model] | None = None,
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
    written += [SELECTION, *(_origin_name(periods[holdout], model) for model in zoo), SCORES]
    if await tables.finished(SCORES) is not None:
        return written

    builder = PanelBuilder(grain, as_of=inputs.as_of, window=inputs.window)
    last_season = periods[max(holdout - SEASON_LENGTH[grain.bucket], 0) : holdout]
    totals = _SeriesTotals(sorted(grain.keys), last_season)
    await read_history(storage, context, snapshot, builder, also=totals.add)
    panel = await asyncio.to_thread(builder.build)
    if inputs.cleansing.respect_events:  # each origin keeps the peaks known events explain (#231)
        panel = panel.with_explained((await explained_periods(storage, context, run_id, panel)).mask)

    async def origin_at(history: Panel, cut: int) -> Origin:
        """The origin without its quantiles, which are in the lake: the scores do not need them."""
        names = {model: _origin_name(history.periods[cut], model) for model in zoo}
        points: dict[str, Matrix] = {}
        scale: Vector = np.empty(0)
        series = await asyncio.to_thread(backtest.known_series, history, cut)
        for model, name in names.items():
            if (table := await tables.finished(name)) is not None:
                points[model], scale = await asyncio.to_thread(_stored, table, len(series), settings.horizon)
        missing = {model: zoo[model] for model in zoo if model not in points}
        if missing:
            made = await asyncio.to_thread(
                backtest.forecast_origin, history, cut, settings, missing, inputs.cleansing, runner
            )
            for number, model in enumerate(missing):
                await tables.write(names[model], await asyncio.to_thread(_table, made, number, history, settings))
                points[model] = made.point[number]
            scale = made.scale
        recorded, scored = backtest.outcomes(history, cut, settings.horizon, series)
        point = np.stack([points[model] for model in zoo])
        return Origin(cut, tuple(zoo), series, point, np.empty((*point.shape, 0)), recorded, scored, scale)

    known = backtest.before_holdout(panel, settings)
    rolling = [await origin_at(known, cut) for cut in cuts]
    value, basis = await asyncio.to_thread(totals.by_series, panel.series)
    scopes = await asyncio.to_thread(backtest.scopes_of, known, value)
    errors = await asyncio.to_thread(backtest.rolling_errors, known, rolling, scopes, settings)
    if (chosen := await tables.finished(SELECTION)) is not None:
        choice = _choice(chosen, errors)
    else:
        choice = backtest.check_choice(await asyncio.to_thread(choose, errors), errors)
        await tables.write(SELECTION, await asyncio.to_thread(_selection, panel, errors, choice, basis))

    final = await origin_at(panel, holdout)  # from here on nothing is chosen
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


def _stored(table: pa.Table, series: int, lags: int) -> tuple[Matrix, Vector]:
    """The forecasts (series, lag) and the MASE scales (series,) that `_table` stored."""
    point = table.column("forecast").to_numpy().reshape(series, lags)
    return point, table.column("mase_scale").to_numpy().reshape(series, lags)[:, 0]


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
