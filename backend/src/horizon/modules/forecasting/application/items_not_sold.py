"""When items were on sale, as a run read it from master data (04-forecasting-engine §4.2; #361, #388).

Only a run with an inventory snapshot needs it: before its launch and after its last sale an item has no stock and no
demand, and those periods without stock are not stockouts. The first step that needs the items reads master data and
writes `items_not_sold` and `item_launches`; later steps and retries read those tables, so a later load of master data
does not change the run.
"""

from __future__ import annotations

import json
from datetime import date
from uuid import UUID

import pyarrow as pa

from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.catalog import api as catalog
from horizon.modules.forecasting.application.run_tables import RunTables

ITEMS_NOT_SOLD, ITEM_LAUNCHES = "items_not_sold", "item_launches"


async def items_not_sold(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, run_id: UUID, as_of: date
) -> pa.Table:
    """The run's items that were no longer sold at `as_of`: `item_code` and `last_day_sold`, null when master data
    does not say it. Reads master data only when the run has no such table yet."""
    tables = RunTables(TenantLake(storage, context), run_id, json.dumps({"as_of": str(as_of)}).encode())
    if (recorded := await tables.finished(ITEMS_NOT_SOLD)) is not None:
        return recorded
    items = await catalog.read_items_no_longer_sold(unit_of_work, context, as_of)
    await tables.write(ITEMS_NOT_SOLD, items)
    return items


async def item_launches(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, run_id: UUID, first_day: date
) -> pa.Table:
    """The run's items launched after `first_day`, the first of its history: `item_code` and `launch_date`. An earlier
    launch has no period before it. Reads master data only when the run has no such table yet."""
    tables = RunTables(TenantLake(storage, context), run_id, json.dumps({"first_day": str(first_day)}).encode())
    if (recorded := await tables.finished(ITEM_LAUNCHES)) is not None:
        return recorded
    items = await catalog.read_items_launched_after(unit_of_work, context, first_day)
    await tables.write(ITEM_LAUNCHES, items)
    return items
