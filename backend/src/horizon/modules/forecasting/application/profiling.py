"""Classify and cleanse the series of a demand snapshot for one forecast run (04-forecasting-engine §3, §4).

The results are two tables under the run's prefix in the lake: `profiles`, a row per series, and `corrections`,
a row per corrected period. The snapshot itself never changes, so a correction is undone by leaving its row out.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import aclosing
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from uuid import UUID

import numpy as np
import pyarrow as pa

from horizon.core.canonical.contracts import DEMAND_HISTORY
from horizon.core.lake import LakePrefix, TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml.classification import CLASSES, UNCLASSIFIED, Classification, classify
from horizon.ml.cleansing import METHOD, OUTLIER, REASONS, STOCKOUT, CleansingSettings, Corrections, cleanse
from horizon.ml.panel import CENSORED, MISSING, OBSERVED, Panel, PanelBuilder
from horizon.modules.forecasting.domain.errors import RunInputsChanged
from horizon.modules.ingestion import api as ingestion

PROFILES, CORRECTIONS = "profiles", "corrections"
_INPUTS = b"horizon.run_inputs"  # schema metadata: what a result was made from
logger = logging.getLogger("horizon.forecasting")

assert DEMAND_HISTORY.fact is not None
# Every key a grain may have; null where the snapshot's grain does not have it. One schema for every run.
_KEYS: list[pa.Field[pa.DataType]] = [pa.field(key, pa.string()) for key in DEMAND_HISTORY.fact.keys]
PROFILES_SCHEMA = pa.schema(
    _KEYS
    + [
        pa.field("demand_class", pa.string()),  # null with a reason in `unclassified`
        pa.field("unclassified", pa.string()),
        pa.field("adi", pa.float64()),  # null for a series without demand, as is cv2
        pa.field("cv2", pa.float64()),
        pa.field("first_period", pa.date32()),  # of the series' rows in the window
        pa.field("last_period", pa.date32()),
        pa.field("observed_periods", pa.int64(), nullable=False),
        pa.field("demand_periods", pa.int64(), nullable=False),  # observed with demand above zero
        pa.field("censored_periods", pa.int64(), nullable=False),
        pa.field("missing_periods", pa.int64(), nullable=False),  # between the first and the last
        pa.field("outliers", pa.int64(), nullable=False),  # corrected periods, by reason
        pa.field("stockouts", pa.int64(), nullable=False),
    ]
)
CORRECTIONS_SCHEMA = pa.schema(
    _KEYS
    + [
        pa.field("period_start", pa.date32(), nullable=False),
        pa.field("reason", pa.string(), nullable=False),
        pa.field("recorded_quantity", pa.float64()),  # null when the stockout's row had none
        pa.field("corrected_quantity", pa.float64(), nullable=False),
        pa.field("expected_quantity", pa.float64(), nullable=False),
        pa.field("limit_quantity", pa.float64()),  # an outlier's; null for a stockout
        pa.field("method", pa.string(), nullable=False),
    ]
)


@dataclass(frozen=True, slots=True)
class ProfilingInputs:
    """With the code's `METHOD`, all that the results depend on."""

    snapshot_id: UUID
    as_of: date  # only periods that had ended by then are used
    window: int  # periods of history
    cleansing: CleansingSettings = field(default_factory=CleansingSettings)

    def as_json(self) -> bytes:
        return json.dumps({**asdict(self), "method": METHOD}, default=str, sort_keys=True).encode()


async def profile_series(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, run_id: UUID, inputs: ProfilingInputs
) -> None:
    """Write the run's `profiles` and `corrections`. Repeating it for the same run changes nothing; a retry
    writes only what an attempt before it did not finish. Raises `RunInputsChanged` for other inputs."""
    lake = TenantLake(storage, context)
    prefixes = {name: lake.layout.forecast_run_table(run_id, name) for name in (CORRECTIONS, PROFILES)}
    finished = [name for name, prefix in prefixes.items() if await lake.has_table(prefix)]
    for name in finished:
        await _check_inputs(lake, prefixes[name], inputs)
    if len(finished) == len(prefixes):
        return
    snapshot = await ingestion.get_snapshot(unit_of_work, context, inputs.snapshot_id)
    builder = PanelBuilder(snapshot.grain, as_of=inputs.as_of, window=inputs.window)
    first, last = builder.first_period, builder.last_period
    wanted = tuple(f for f in snapshot.files if f.periods.last >= first and f.periods.first <= last)
    async with aclosing(ingestion.read_snapshot(storage, context, replace(snapshot, files=wanted))) as files:
        async for rows in files:
            await asyncio.to_thread(builder.add, rows)
    results = await asyncio.to_thread(_results, builder, inputs)
    for name, prefix in prefixes.items():
        if name not in finished:
            await lake.write_table(prefix, results[name])
    counts = {name: table.num_rows for name, table in results.items()}
    logger.info("series profiled", extra={"run_id": str(run_id), "snapshot_id": str(inputs.snapshot_id), **counts})


async def read_profiles(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    return await _read(storage, context, run_id, PROFILES)


async def read_corrections(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    return await _read(storage, context, run_id, CORRECTIONS)


async def _read(storage: ObjectStorage, context: TenantContext, run_id: UUID, name: str) -> pa.Table:
    lake = TenantLake(storage, context)
    return await lake.read_table(lake.layout.forecast_run_table(run_id, name))


async def _check_inputs(lake: TenantLake, prefix: LakePrefix, inputs: ProfilingInputs) -> None:
    table = await lake.read_table(prefix)
    if (table.schema.metadata or {}).get(_INPUTS) != inputs.as_json():
        raise RunInputsChanged("this run has results made from other inputs")


def _results(builder: PanelBuilder, inputs: ProfilingInputs) -> dict[str, pa.Table]:
    panel = builder.build()
    classes = classify(panel)
    corrections = cleanse(panel, classes, inputs.cleansing)
    metadata = {_INPUTS: inputs.as_json()}
    return {
        PROFILES: _profiles(panel, classes, corrections).replace_schema_metadata(metadata),
        CORRECTIONS: _corrections(panel, corrections).replace_schema_metadata(metadata),
    }


def _profiles(panel: Panel, classes: Classification, corrections: Corrections) -> pa.Table:
    count, periods = panel.state.shape
    present = panel.state != MISSING
    any_row = present.any(axis=1)
    first = np.argmax(present, axis=1)
    last = periods - 1 - np.argmax(present[:, ::-1], axis=1)
    observed = panel.state == OBSERVED
    names = np.array([*CLASSES, *[None] * len(UNCLASSIFIED)], dtype=object)
    reasons = np.array([*[None] * len(CLASSES), *UNCLASSIFIED.values()], dtype=object)

    def corrected(reason: int) -> np.ndarray[tuple[int], np.dtype[np.int64]]:
        return np.bincount(corrections.series[corrections.reason == reason], minlength=count)

    columns = {
        "demand_class": names[classes.code],
        "unclassified": reasons[classes.code],
        "adi": pa.array(classes.adi, from_pandas=True),
        "cv2": pa.array(classes.cv2, from_pandas=True),
        "first_period": pa.array(panel.periods[first], mask=~any_row),
        "last_period": pa.array(panel.periods[last], mask=~any_row),
        "observed_periods": observed.sum(axis=1),
        "demand_periods": (observed & (panel.quantity > 0)).sum(axis=1),
        "censored_periods": (panel.state == CENSORED).sum(axis=1),
        "missing_periods": np.where(any_row, last - first + 1 - present.sum(axis=1), 0),
        "outliers": corrected(OUTLIER),
        "stockouts": corrected(STOCKOUT),
    }
    return _table(panel.series, columns, PROFILES_SCHEMA)


def _corrections(panel: Panel, corrections: Corrections) -> pa.Table:
    columns = {
        "period_start": panel.periods[corrections.period],
        "reason": np.array(REASONS, dtype=object)[corrections.reason],
        "recorded_quantity": pa.array(corrections.recorded, from_pandas=True),
        "corrected_quantity": corrections.corrected,
        "expected_quantity": corrections.expected,
        "limit_quantity": pa.array(corrections.limit, from_pandas=True),
        "method": pa.repeat(METHOD, len(corrections)),
    }
    return _table(panel.series.take(corrections.series), columns, CORRECTIONS_SCHEMA)


def _table(series: pa.Table, columns: dict[str, object], schema: pa.Schema) -> pa.Table:
    keys = {name: series.column(name) for name in series.column_names}
    absent = pa.nulls(series.num_rows, pa.string())
    return pa.table({f.name: columns.get(f.name, keys.get(f.name, absent)) for f in schema}, schema=schema)
