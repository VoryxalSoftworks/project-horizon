"""The items that master data says are no longer sold, as a run read them (04-forecasting-engine §4.2; #361).

Only a run with an inventory snapshot needs them: after its last sale such an item has no stock and no demand, and the
periods without stock are not stockouts. The first step that needs the items reads master data and writes
`items_not_sold`; later steps and retries read that table, so a later load of master data does not change the run.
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

ITEMS_NOT_SOLD = "items_not_sold"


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
