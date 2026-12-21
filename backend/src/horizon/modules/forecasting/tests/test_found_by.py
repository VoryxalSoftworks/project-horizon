"""Who found a stockout: the tenant's file or inventory (issue #230)."""

from datetime import date, timedelta
from uuid import uuid4

import numpy as np
import pyarrow as pa

from horizon.core.canonical.contracts import INVENTORY_SNAPSHOT
from horizon.core.canonical.validation import arrow_schema
from horizon.ml.panel import CENSORED, OBSERVED, Panel, complete_periods
from horizon.ml.stockouts import StockBuilder
from horizon.modules.forecasting.application.profiling import CORRECTIONS, ProfilingInputs, _results

WEEKS = 30
PERIODS = complete_periods("week", date(2026, 12, 7), WEEKS)


def day(index: int) -> date:
    return date.fromisoformat(str(PERIODS[index]))


def test_each_stockout_says_who_found_it() -> None:
    quantity = np.array([[10.0 + n % 2 for n in range(WEEKS)]])
    quantity[0, [10, 20, 25]] = 2.0
    state = np.full(quantity.shape, OBSERVED, dtype=np.int8)
    state[0, [10, 25]] = CENSORED  # the file marks weeks 10 and 25; week 25 also had empty shelves
    recorded = Panel(pa.table({"item_code": ["A"]}), "week", PERIODS, quantity, state)
    stock = StockBuilder(recorded)
    rows = [
        {"item_code": "A", "location_code": "01", "snapshot_date": day(index), "on_hand": 0.0} for index in (20, 25)
    ]
    stock.add(pa.Table.from_pylist(rows, schema=arrow_schema(INVENTORY_SNAPSHOT)))

    inputs = ProfilingInputs(uuid4(), as_of=day(0) + timedelta(weeks=WEEKS), window=WEEKS)
    corrections = _results(recorded, stock, inputs)
    found = {(row["period_start"], row["found_by"]) for row in corrections[CORRECTIONS].to_pylist()}
    assert found == {(day(10), "tenant"), (day(20), "inventory"), (day(25), "tenant")}
