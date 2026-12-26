"""The ABC × XYZ segment of every item-location of a run, with its default service level (06-inventory-optimization §5).

A step of the forecast run: it writes the table `segments` next to the run's other tables, so the run's output manifest
covers it and it never changes. It uses the settings saved before the run was registered, so a retry sees the same
ones and later ones count from the next run on.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from uuid import UUID

import numpy as np
import pyarrow as pa

from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml.segmentation import METHOD, Limits, by_item_location, segment
from horizon.modules.forecasting import api as forecasting
from horizon.modules.inventory.application.settings import get_settings
from horizon.modules.inventory.domain.segmentation import SegmentationSettings

SEGMENTS = "segments"
logger = logging.getLogger("horizon.inventory")

_FIELDS: list[pa.Field[pa.DataType]] = [
    pa.field("item_code", pa.string(), nullable=False),
    pa.field("location_code", pa.string()),  # null when the history has no locations
    pa.field("demand_type", pa.string()),  # which one was used, when the history has them
    pa.field("abc", pa.string(), nullable=False),
    pa.field("xyz", pa.string(), nullable=False),
    pa.field("service_level", pa.float64(), nullable=False),  # the segment's default, 0 to 1
    pa.field("worth", pa.float64()),  # of the last season; null when the history does not say, which is C
    pa.field("worth_basis", pa.string(), nullable=False),  # value, or quantity when no row has a value
    pa.field("variation", pa.float64()),  # of the de-seasonalised demand; null when not measured, which is Z
    pa.field("unmeasured", pa.string()),  # why: no_demand or short_history
]
SEGMENTS_SCHEMA = pa.schema(_FIELDS)


async def segment_run(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, run_id: UUID
) -> list[str]:
    """Write the run's `segments` and return its name, once the run is profiled. Repeating it changes nothing."""
    run = await forecasting.get_run(unit_of_work, context, run_id)
    settings = await get_settings(unit_of_work, context, before=run.created_at)
    inputs = {**asdict(settings), "method": METHOD}
    tables = forecasting.RunTables(TenantLake(storage, context), run_id, json.dumps(inputs, sort_keys=True).encode())
    if await tables.finished(SEGMENTS) is None:
        history = await forecasting.run_history(unit_of_work, storage, context, run_id)
        table = await asyncio.to_thread(segments_of, history, settings)
        await tables.write(SEGMENTS, table)
        logger.info(
            "item-locations segmented",
            extra={
                "run_id": str(run_id),
                "item_locations": table.num_rows,
                "without_worth": table.column("worth").null_count,
                "unmeasured": table.column("variation").null_count,
            },
        )
    return [SEGMENTS]


async def read_segments(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    """The run's `segments` (`SEGMENTS_SCHEMA`). Raises `InvalidLakePath` for a run without them: one made before
    this step, or another tenant's."""
    lake = TenantLake(storage, context)
    return await lake.read_table(lake.layout.forecast_run_table(run_id, SEGMENTS))


def segments_of(history: forecasting.RunHistory, settings: SegmentationSettings) -> pa.Table:
    panel, (value, quantity) = by_item_location(history.panel, history.value, history.quantity)
    valued = bool(np.isfinite(value).any())  # of the demand types used: orders often have none, and invoices do
    worth, basis = (value, "value") if valued else (quantity, "quantity")
    limits = Limits(settings.a_share, settings.b_share, settings.x_limit, settings.y_limit)
    found = segment(panel, worth, limits)
    count = panel.series.num_rows
    levels = [settings.service_levels[abc + xyz] for abc, xyz in zip(found.abc, found.xyz, strict=True)]
    columns = {
        **{name: panel.series.column(name) for name in panel.series.column_names},
        "abc": pa.array(found.abc, pa.string()),
        "xyz": pa.array(found.xyz, pa.string()),
        "service_level": pa.array(levels, pa.float64()),
        "worth": pa.array(worth, from_pandas=True),  # NaN is null
        "worth_basis": pa.array(np.repeat(np.array([basis], dtype=object), count), pa.string()),
        "variation": pa.array(found.variation, from_pandas=True),
        "unmeasured": pa.array(found.reason, pa.string()),
    }
    absent = pa.nulls(count, pa.string())
    return pa.table([columns.get(field.name, absent) for field in SEGMENTS_SCHEMA], schema=SEGMENTS_SCHEMA)
