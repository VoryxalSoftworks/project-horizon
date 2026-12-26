"""The forecast of a run: each series by the models its backtest chose, after the as-of date (04-forecasting-engine
§12.1). The run's backtest must be finished: its `selection` names the models of every series, and
`selection_weights` how much each counts.

Given an inventory snapshot, the series are trained as in the backtest: the stockouts it finds are filled with their
expected demand, up to the end of an item's sales (§4.2; #353).

The table `forecast` has a row per series and lag. Its order, by series and lag, is part of the format. A run that
averages models also has `forecast_errors`, a row per series: what its backtest missed (`rolling_errors`), at the level
the series has now. The range of any group of series comes from their sums (`horizon.core.ranges`; #401).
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
from horizon.ml import backtest, calibration, cleansing, forecast, global_model, selection, stockouts
from horizon.ml.backtest import AnyModel, BacktestSettings, GlobalModel, Runner
from horizon.ml.classification import CLASSES
from horizon.ml.cleansing import CleansingSettings
from horizon.ml.panel import PanelBuilder
from horizon.modules.forecasting.application.backtesting import (
    ROLLING_ERRORS,
    SELECTION,
    calibration_of,
    errors_of,
    errors_table,
    read_calibration,
    read_weights,
)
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
from horizon.modules.ingestion import api as ingestion

FORECAST = "forecast"
ERRORS = "forecast_errors"
logger = logging.getLogger("horizon.forecasting")


def forecast_schema(quantiles: Sequence[float]) -> pa.Schema:
    return pa.schema(
        KEYS
        + [
            pa.field("model", pa.string(), nullable=False),
            pa.field("lag", pa.int32(), nullable=False),
            pa.field("period_start", pa.date32(), nullable=False),
            pa.field("forecast", pa.float64(), nullable=False),
            *(pa.field(f"p{100 * q:g}", pa.float64(), nullable=False) for q in quantiles),
        ]
    )


@dataclass(frozen=True, slots=True)
class ForecastInputs:
    """With the models and the method versions, all that the forecast depends on. `window` and `cleansing` are
    the backtest's: the selection must be of the same series."""

    snapshot_id: UUID
    as_of: date
    window: int
    horizon: int
    quantiles: tuple[float, ...] = (0.1, 0.5, 0.9)
    cleansing: CleansingSettings = field(default_factory=CleansingSettings)
    inventory_snapshot_id: UUID | None = None  # its balances find stockouts the demand does not mark

    def as_json(self, models: Sequence[str]) -> bytes:
        methods = {
            "calibration": calibration.METHOD,
            "cleansing": cleansing.METHOD,
            "forecast": forecast.METHOD,
            "global_model": global_model.METHOD,
        }
        fields = asdict(self)
        if fields["inventory_snapshot_id"] is None:  # the inputs of a run without inventory stay as they were
            del fields["inventory_snapshot_id"]
        else:
            methods["stockouts"] = stockouts.METHOD
        body = {**fields, "methods": methods, "models": list(models)}
        return json.dumps(body, default=str, sort_keys=True).encode()


async def forecast_series(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    run_id: UUID,
    inputs: ForecastInputs,
    *,
    models: Mapping[str, AnyModel] | None = None,
    runner: Runner = map,
) -> list[str]:
    """Write the run's `forecast`, and `forecast_errors` when its backtest has them, and return their names. `models`
    are the backtest's, without seasonal naive. Repeating it changes nothing; raises `RunInputsChanged` for other
    inputs."""
    zoo = backtest.with_benchmark(models or {})
    tables = RunTables(TenantLake(storage, context), run_id, inputs.as_json(tuple(zoo)))
    if await tables.finished(FORECAST) is not None:
        return [FORECAST] if await tables.finished(ERRORS) is None else [ERRORS, FORECAST]
    chosen = await read_run_table(storage, context, run_id, SELECTION)
    snapshot = await ingestion.get_snapshot(unit_of_work, context, inputs.snapshot_id)
    builder = PanelBuilder(snapshot.grain, as_of=inputs.as_of, window=inputs.window)
    await read_history(storage, context, snapshot, builder)
    panel = await asyncio.to_thread(builder.build)
    if inputs.cleansing.respect_events:  # the peaks known events explain stay in the target (#231)
        panel = panel.with_explained((await explained_periods(storage, context, run_id, panel)).mask)
    if any(isinstance(model, GlobalModel) for model in zoo.values()):  # the calendar ahead, for a global model
        panel = panel.with_ahead(await ahead_features(storage, context, run_id, panel, inputs.horizon))
    if inputs.inventory_snapshot_id is not None:
        panel, ended, launches = await with_balances(
            unit_of_work,
            storage,
            context,
            run_id,
            panel,
            inventory_snapshot_id=inputs.inventory_snapshot_id,
            as_of=inputs.as_of,
        )
        panel = panel.with_not_sold(await asyncio.to_thread(stockouts.not_sold, panel, ended, launches))
    keys = panel.series.column_names
    if not chosen.select(keys).cast(panel.series.schema).equals(panel.series):
        raise RunInputsChanged("the run's selection is of other series")
    weights = await read_weights(storage, context, run_id, chosen, list(zoo))
    if weights is None:  # one model per series, with that model's calibration
        position = pc.index_in(chosen.column("model"), value_set=pa.array(list(zoo), pa.string()))
        if position.null_count:
            raise RunInputsChanged("the run's selection names a model that is not among the models")
        calibrated, shift_of = list(zoo), np.asarray(position, dtype=np.int64)
        weights = selection.one_model(shift_of, len(zoo))
    else:  # the average has its own
        calibrated = [*zoo, backtest.CHOSEN]
        shift_of = np.full(chosen.num_rows, len(zoo), dtype=np.int64)
    made = await asyncio.to_thread(
        forecast.forecast_future,
        panel,
        weights,
        zoo,
        horizon=inputs.horizon,
        quantiles=inputs.quantiles,
        cleansing=inputs.cleansing,
        runner=runner,
    )
    stored = await read_calibration(storage, context, run_id)
    shifts = await asyncio.to_thread(_calibration, stored, calibrated, inputs)
    classes = _class_codes(chosen.column("demand_class").to_pylist())
    made = replace(
        made,
        quantiles=shifts.apply(shift_of[made.series], classes[made.series], np.asarray(made.quantiles), made.scale),
    )
    written = [FORECAST]
    if await tables.lake.has_table(tables.lake.layout.forecast_run_table(run_id, ROLLING_ERRORS)):
        written = [ERRORS, FORECAST]  # in this order: a run with its forecast is done
        if await tables.finished(ERRORS) is None:
            missed = errors_of(await read_run_table(storage, context, run_id, ROLLING_ERRORS))[made.series]
            unit = np.where(np.isfinite(made.scale) & (made.scale > 0), made.scale, np.nan)[:, None]
            await tables.write(ERRORS, errors_table(panel.series.take(made.series), missed * unit))
    names = np.array(chosen.column("model").to_pylist(), dtype=object)
    await tables.write(FORECAST, await asyncio.to_thread(_table, made, panel.series, names, inputs))
    logger.info(
        "series forecast",
        extra={"run_id": str(run_id), "series": len(made.series), "horizon": inputs.horizon, "models": len(zoo)},
    )
    return written


async def read_forecast_errors(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    return await read_run_table(storage, context, run_id, ERRORS)


async def read_forecast(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    return await read_run_table(storage, context, run_id, FORECAST)


def _calibration(table: pa.Table, models: list[str], inputs: ForecastInputs) -> calibration.Calibration:
    """The backtest's calibration, for the same models and quantiles; raises `RunInputsChanged` otherwise."""
    lags = int(pc.max(table.column("lag")).as_py() or 0)
    settings = BacktestSettings(horizon=lags, step=1, decision_lag=(1, 1), quantiles=inputs.quantiles)
    return calibration_of(table, models, settings)


def _class_codes(names: list[str | None]) -> npt.NDArray[np.int8]:
    """The selection's demand classes as codes of `horizon.ml.classification`; unclassified past them."""
    code = {name: number for number, name in enumerate(CLASSES)}
    return np.array([code.get(name, len(CLASSES)) if name else len(CLASSES) for name in names], dtype=np.int8)


def _table(made: forecast.Future, series: pa.Table, names: npt.NDArray[np.object_], inputs: ForecastInputs) -> pa.Table:
    count, lags = made.point.shape
    columns: dict[str, object] = {
        "model": names[np.repeat(made.series, lags)],
        "lag": np.tile(np.arange(1, lags + 1, dtype=np.int32), count),
        "period_start": pa.array(np.tile(made.periods, count)),
        "forecast": made.point.reshape(-1),
    }
    for position, quantile in enumerate(inputs.quantiles):
        columns[f"p{100 * quantile:g}"] = made.quantiles[..., position].reshape(-1)
    return keyed_table(series.take(np.repeat(made.series, lags)), columns, forecast_schema(inputs.quantiles))
