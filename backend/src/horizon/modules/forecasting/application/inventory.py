"""What the backtest and the final forecast of a run read of its inventory snapshot (04-forecasting-engine §4.2)."""

from __future__ import annotations

import asyncio
from datetime import date
from uuid import UUID

import pyarrow as pa

from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml.panel import Panel
from horizon.ml.stockouts import StockBuilder
from horizon.modules.forecasting.application.items_not_sold import item_launches, items_not_sold
from horizon.modules.forecasting.application.run_tables import read_inventory
from horizon.modules.ingestion import api as ingestion


async def with_balances(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    run_id: UUID,
    panel: Panel,
    *,
    inventory_snapshot_id: UUID,
    as_of: date,
) -> tuple[Panel, pa.Table, pa.Table]:
    """`panel` with the balances of the snapshot, the run's items that are no longer sold, and those launched
    after the start of its history. The caller says from which history an end of sales without a date is deduced
    (`horizon.ml.stockouts.not_sold`)."""
    inventory = await ingestion.get_inventory_snapshot(unit_of_work, context, inventory_snapshot_id)
    stock = StockBuilder(panel)
    await read_inventory(storage, context, inventory, stock)
    ended = await items_not_sold(unit_of_work, storage, context, run_id, as_of)
    launches = await item_launches(unit_of_work, storage, context, run_id, stock.first_day)
    return panel.with_stock(await asyncio.to_thread(stock.build)), ended, launches
