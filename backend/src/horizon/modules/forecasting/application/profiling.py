"""Classify and cleanse the series of a demand snapshot for one forecast run (04-forecasting-engine §3, §4).

The results are two tables under the run's prefix in the lake: `profiles`, a row per series, and `corrections`,
a row per corrected period. The snapshot itself never changes, so a correction is undone by leaving its row out.
A peak a known event explains is kept: its row has the reason `event`, its recorded quantity as the corrected one,
and names the event (#231). The run's calendar features must be made first, unless `respect_events` is off.

Given an inventory snapshot, the periods without stock that sold less than expected are censored as well (#230);
each stockout's row says whether the tenant's file marked it or inventory found it. Before an item's launch
(#388) and after the end of its sales (#361) nothing is censored that way: the run records those dates of master data.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import date
from uuid import UUID

import numpy as np
import pyarrow as pa

from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml.calendar.explained import Explained
from horizon.ml.classification import CLASSES, UNCLASSIFIED, Classification
from horizon.ml.cleansing import EVENT, METHOD, OUTLIER, REASONS, STOCKOUT, CleansingSettings, Corrections, cleanse
from horizon.ml.panel import CENSORED, MISSING, OBSERVED, Panel, PanelBuilder
from horizon.ml.stockouts import METHOD as STOCKOUT_METHOD
from horizon.ml.stockouts import Mask, StockBuilder, mark_stockouts, not_sold
from horizon.modules.forecasting.application.calendar import explained_periods
from horizon.modules.forecasting.application.items_not_sold import (
    ITEM_LAUNCHES,
    ITEMS_NOT_SOLD,
    item_launches,
    items_not_sold,
)
from horizon.modules.forecasting.application.run_tables import (
    KEYS,
    RunTables,
    keyed_table,
    read_history,
    read_inventory,
    read_run_table,
)
from horizon.modules.forecasting.domain.errors import HistoryTooShort
from horizon.modules.ingestion import api as ingestion

PROFILES, CORRECTIONS = "profiles", "corrections"
logger = logging.getLogger("horizon.forecasting")

PROFILES_SCHEMA = pa.schema(
    KEYS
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
        pa.field("event_peaks", pa.int64(), nullable=False),  # peaks kept, explained by an event
    ]
)
CORRECTIONS_SCHEMA = pa.schema(
    KEYS
    + [
        pa.field("period_start", pa.date32(), nullable=False),
        pa.field("reason", pa.string(), nullable=False),
        pa.field("recorded_quantity", pa.float64()),  # null when the stockout's row had none
        pa.field("corrected_quantity", pa.float64(), nullable=False),
        pa.field("expected_quantity", pa.float64(), nullable=False),
        pa.field("limit_quantity", pa.float64()),  # an outlier's; null for a stockout
        pa.field("method", pa.string(), nullable=False),
        pa.field("found_by", pa.string()),  # a stockout's: "tenant" (its file marked it) or "inventory"
        pa.field("event", pa.string()),  # what explains a kept peak (`promotion, black_friday`); null otherwise
    ]
)
TENANT, INVENTORY = "tenant", "inventory"


@dataclass(frozen=True, slots=True)
class ProfilingInputs:
    """With the code's `METHOD`, all that the results depend on."""

    snapshot_id: UUID
    as_of: date  # only periods that had ended by then are used
    window: int  # periods of history
    cleansing: CleansingSettings = field(default_factory=CleansingSettings)
    inventory_snapshot_id: UUID | None = None  # its balances find stockouts the demand does not mark

    def as_json(self) -> bytes:
        fields = asdict(self)
        if fields["inventory_snapshot_id"] is None:  # the inputs of a run without inventory stay as they were
            del fields["inventory_snapshot_id"]
        else:
            fields["stockout_method"] = STOCKOUT_METHOD
        return json.dumps({**fields, "method": METHOD}, default=str, sort_keys=True).encode()


async def profile_series(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, run_id: UUID, inputs: ProfilingInputs
) -> list[str]:
    """Write the run's `profiles` and `corrections`, and return their names. Repeating it for the same run changes
    nothing; a retry writes only what an attempt before it did not finish. Raises `RunInputsChanged` for other
    inputs, and `HistoryTooShort` when no series has a recorded period."""
    tables = RunTables(TenantLake(storage, context), run_id, inputs.as_json())
    missing = [name for name in (CORRECTIONS, PROFILES) if await tables.finished(name) is None]
    dates = [] if inputs.inventory_snapshot_id is None else [ITEMS_NOT_SOLD, ITEM_LAUNCHES]
    names = [*dates, CORRECTIONS, PROFILES]
    if not missing:
        return names
    snapshot = await ingestion.get_snapshot(unit_of_work, context, inputs.snapshot_id)
    builder = PanelBuilder(snapshot.grain, as_of=inputs.as_of, window=inputs.window)
    await read_history(storage, context, snapshot, builder)
    panel = await asyncio.to_thread(builder.build)
    if not np.isfinite(panel.quantity).any():
        # Without this the run would end well, empty, and take the place of the published one.
        raise HistoryTooShort("the data has no recorded period in the run's window")
    events = None
    if inputs.cleansing.respect_events:
        events = await explained_periods(storage, context, run_id, panel)
        panel = panel.with_explained(events.mask)
    stock, ended, launches = StockBuilder(panel), None, None
    if inputs.inventory_snapshot_id is not None:
        inventory = await ingestion.get_inventory_snapshot(unit_of_work, context, inputs.inventory_snapshot_id)
        await read_inventory(storage, context, inventory, stock)
        ended = await items_not_sold(unit_of_work, storage, context, run_id, inputs.as_of)
        launches = await item_launches(unit_of_work, storage, context, run_id, stock.first_day)
    results = await asyncio.to_thread(_results, panel, stock, inputs, events, ended, launches)
    for name in missing:
        await tables.write(name, results[name])
    counts = {name: table.num_rows for name, table in results.items()}
    logger.info("series profiled", extra={"run_id": str(run_id), "snapshot_id": str(inputs.snapshot_id), **counts})
    return names


async def read_profiles(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    return await read_run_table(storage, context, run_id, PROFILES)


async def read_corrections(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    return await read_run_table(storage, context, run_id, CORRECTIONS)


def _results(
    recorded: Panel,
    stock: StockBuilder,
    inputs: ProfilingInputs,
    events: Explained | None,
    ended: pa.Table | None = None,
    launches: pa.Table | None = None,
) -> dict[str, pa.Table]:
    recorded = recorded.with_stock(stock.build())
    if ended is not None:
        recorded = recorded.with_not_sold(not_sold(recorded, ended, launches))
    panel, classes, found = mark_stockouts(recorded, inputs.cleansing)
    corrections = cleanse(panel, classes, inputs.cleansing)
    return {
        PROFILES: _profiles(panel, classes, corrections),
        CORRECTIONS: _corrections(panel, corrections, found, events),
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

    columns: dict[str, object] = {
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
        "event_peaks": corrected(EVENT),
    }
    return keyed_table(panel.series, columns, PROFILES_SCHEMA)


def _corrections(panel: Panel, corrections: Corrections, found: Mask, events: Explained | None) -> pa.Table:
    by_inventory = found[corrections.series, corrections.period]
    found_by = np.where(by_inventory, INVENTORY, TENANT).astype(object)
    found_by[corrections.reason != STOCKOUT] = None
    kept = np.flatnonzero(corrections.reason == EVENT)
    named = np.full(len(corrections), None, dtype=object)
    if events is not None:
        for row in kept:
            named[row] = events.names(int(corrections.series[row]), int(corrections.period[row]))
    columns: dict[str, object] = {
        "period_start": panel.periods[corrections.period],
        "reason": np.array(REASONS, dtype=object)[corrections.reason],
        "recorded_quantity": pa.array(corrections.recorded, from_pandas=True),
        "corrected_quantity": corrections.corrected,
        "expected_quantity": corrections.expected,
        "limit_quantity": pa.array(corrections.limit, from_pandas=True),
        "method": pa.repeat(METHOD, len(corrections)),
        "found_by": found_by,
        "event": pa.array(named, pa.string()),
    }
    return keyed_table(panel.series.take(corrections.series), columns, CORRECTIONS_SCHEMA)
