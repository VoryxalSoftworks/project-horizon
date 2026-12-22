"""Who found a stockout: the tenant's file or inventory (issue #230)."""

import json
from dataclasses import replace
from datetime import date, timedelta
from uuid import uuid4

import numpy as np
import pyarrow as pa

from horizon.core.canonical.contracts import INVENTORY_SNAPSHOT
from horizon.core.canonical.validation import arrow_schema
from horizon.ml.backtest import BacktestSettings, choose_lowest_error
from horizon.ml.calendar.explained import EXPLAINING, Explained
from horizon.ml.panel import CENSORED, OBSERVED, Panel, complete_periods
from horizon.ml.stockouts import METHOD, StockBuilder
from horizon.modules.forecasting.application.backtesting import BacktestInputs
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
    corrections = _results(recorded, stock, inputs, None)
    found = {(row["period_start"], row["found_by"]) for row in corrections[CORRECTIONS].to_pylist()}
    assert found == {(day(10), "tenant"), (day(20), "inventory"), (day(25), "tenant")}


def test_a_kept_event_peak_and_a_stockout_from_inventory_in_one_series() -> None:
    quantity = np.array([[10.0 + n % 2 for n in range(WEEKS)]])
    quantity[0, 15], quantity[0, 20] = 60.0, 2.0
    state = np.full(quantity.shape, OBSERVED, dtype=np.int8)
    recorded = Panel(pa.table({"item_code": ["A"]}), "week", PERIODS, quantity, state)
    mask = np.zeros(quantity.shape, dtype=bool)
    mask[0, 15] = True
    flags = np.zeros((2, len(EXPLAINING)), dtype=bool)
    flags[1, 0] = True
    events = Explained(mask, mask.astype(np.int64), flags)
    stock = StockBuilder(recorded)
    row = {"item_code": "A", "location_code": "01", "snapshot_date": day(20), "on_hand": 0.0}
    stock.add(pa.Table.from_pylist([row], schema=arrow_schema(INVENTORY_SNAPSHOT)))

    inputs = ProfilingInputs(uuid4(), as_of=day(0) + timedelta(weeks=WEEKS), window=WEEKS)
    results = _results(recorded.with_explained(mask), stock, inputs, events)
    rows = {row["period_start"]: row for row in results[CORRECTIONS].to_pylist()}
    assert set(rows) == {day(15), day(20)}
    peak, stockout = rows[day(15)], rows[day(20)]
    assert (peak["reason"], peak["corrected_quantity"], peak["found_by"]) == ("event", 60.0, None)
    assert peak["event"] == next(iter(EXPLAINING.values()))
    assert (stockout["reason"], stockout["found_by"], stockout["event"]) == ("stockout", "inventory", None)


def test_the_stockout_rule_is_named_only_in_the_inputs_of_a_run_with_inventory() -> None:
    settings = BacktestSettings(horizon=4, step=4, decision_lag=(1, 2))
    profiling = ProfilingInputs(uuid4(), as_of=day(0), window=WEEKS)
    backtest = BacktestInputs(uuid4(), as_of=day(0), window=WEEKS, settings=settings)

    alone = json.loads(profiling.as_json()), json.loads(backtest.as_json(["mean"], choose_lowest_error))
    assert set(alone[0]) == {"snapshot_id", "as_of", "window", "cleansing", "method"}
    assert set(alone[1]["methods"]) == {"backtest", "calibration", "cleansing", "global_model"}

    given = uuid4()
    profiled = json.loads(replace(profiling, inventory_snapshot_id=given).as_json())
    assert profiled == {**alone[0], "inventory_snapshot_id": str(given), "stockout_method": METHOD}
    tested = json.loads(replace(backtest, inventory_snapshot_id=given).as_json(["mean"], choose_lowest_error))
    assert tested["methods"] == {**alone[1]["methods"], "stockouts": METHOD}
