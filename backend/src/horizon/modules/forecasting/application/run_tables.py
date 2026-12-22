"""What the steps of a forecast run share: reading the history of a snapshot, and tables under the run's prefix.

Every table names the inputs it was made from in its schema metadata. A run's results never change, so a step
that finds its table finished checks the inputs and goes on.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, replace
from typing import cast
from uuid import UUID

import pyarrow as pa

from horizon.core.canonical.contracts import DEMAND_HISTORY
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.ml.panel import PanelBuilder
from horizon.ml.stockouts import StockBuilder
from horizon.modules.forecasting.domain.errors import RunInputsChanged
from horizon.modules.ingestion import api as ingestion

_INPUTS = b"horizon.run_inputs"

assert DEMAND_HISTORY.fact is not None
# Every key a grain may have; null where the snapshot's grain does not have it. One schema for every run.
KEYS: list[pa.Field[pa.DataType]] = [pa.field(key, pa.string()) for key in DEMAND_HISTORY.fact.keys]


@dataclass(frozen=True, slots=True)
class RunTables:
    """The tables of one run, all made from `inputs`."""

    lake: TenantLake
    run_id: UUID
    inputs: bytes

    async def finished(self, name: str) -> pa.Table | None:
        """The table, or None if it is not finished. Raises `RunInputsChanged` if it was made from other inputs."""
        prefix = self.lake.layout.forecast_run_table(self.run_id, name)
        if not await self.lake.has_table(prefix):
            return None
        table = await self.lake.read_table(prefix)
        if (table.schema.metadata or {}).get(_INPUTS) != self.inputs:
            raise RunInputsChanged("this run has results made from other inputs")
        return table

    async def write(self, name: str, table: pa.Table) -> None:
        prefix = self.lake.layout.forecast_run_table(self.run_id, name)
        metadata = {**(table.schema.metadata or {}), _INPUTS: self.inputs}  # a table's own metadata stays
        await self.lake.write_table(prefix, table.replace_schema_metadata(metadata))


async def read_run_table(storage: ObjectStorage, context: TenantContext, run_id: UUID, name: str) -> pa.Table:
    lake = TenantLake(storage, context)
    return await lake.read_table(lake.layout.forecast_run_table(run_id, name))


async def read_history(
    storage: ObjectStorage,
    context: TenantContext,
    snapshot: ingestion.DemandSnapshot,
    builder: PanelBuilder,
    also: Callable[[pa.Table], None] | None = None,
) -> None:
    """Add the rows of the snapshot to `builder`, reading only files that have periods of its window. `also` gets
    each of those files too."""
    first, last = builder.first_period, builder.last_period
    wanted = tuple(f for f in snapshot.files if f.periods.last >= first and f.periods.first <= last)
    async with aclosing(ingestion.read_snapshot(storage, context, replace(snapshot, files=wanted))) as files:
        async for rows in files:
            await asyncio.to_thread(builder.add, rows)
            if also is not None:
                await asyncio.to_thread(also, rows)


async def read_inventory(
    storage: ObjectStorage, context: TenantContext, snapshot: ingestion.InventorySnapshot, builder: StockBuilder
) -> None:
    """Add the balances of the snapshot to `builder`, reading only files that have days of its periods."""
    first, end = builder.first_day, builder.end_day
    wanted = tuple(f for f in snapshot.files if f.periods.last >= first and f.periods.first < end)
    async with aclosing(ingestion.read_snapshot(storage, context, replace(snapshot, files=wanted))) as files:
        async for rows in files:
            await asyncio.to_thread(builder.add, rows)


def keyed_table(series: pa.Table, columns: dict[str, object], schema: pa.Schema) -> pa.Table:
    """`columns` next to the grain keys of `series`, in `schema`."""
    keys = {name: series.column(name) for name in series.column_names}
    absent = pa.nulls(series.num_rows, pa.string())
    arrays = {f.name: columns.get(f.name, keys.get(f.name, absent)) for f in schema}
    return pa.table(cast("dict[str, pa.Array[pa.Scalar[pa.DataType]]]", arrays), schema=schema)
