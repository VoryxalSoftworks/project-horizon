"""Inventory snapshots at item × location × period, consistent with the stockouts in demand.

01-domain-model §2.2 (InventorySnapshot) and the stockout rule of 04-forecasting-engine §4: zero stock on
hand during a period with lower-than-expected sales marks it censored.
"""

from collections import defaultdict
from datetime import date
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
import pytest

from horizon.synthetic import resolve, write_dataset
from horizon.synthetic.hierarchies import build_master_data
from horizon.synthetic.inventory import in_transit_after_stockout, stockout_schedule

PAIR = ("item_code", "location_code")
SELLING = ("observed", "recorded_zero")  # the extract holds the full demand


@pytest.fixture(scope="module")
def several_blocks(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """600 series: three RNG blocks, with items whose series straddle a block border."""
    out = tmp_path_factory.mktemp("several_blocks")
    write_dataset(resolve("tiny", series=600, years=1), out)
    return out


def _inventory(out: Path) -> pa.Table:
    return pq.read_table(out / "canonical/inventory_snapshot.parquet")


def _key(row: dict[str, object], when: str) -> tuple[object, object, object]:
    return (row["item_code"], row["location_code"], row[when])


def _states_by_pair(truth: pa.Table) -> dict[tuple[object, object, object], set[str]]:
    states: dict[tuple[object, object, object], set[str]] = defaultdict(set)
    for row in truth.select([*PAIR, "period_start", "truth_state"]).to_pylist():
        states[_key(row, "period_start")].add(str(row["truth_state"]))
    return states


def test_a_pair_shares_one_stockout_schedule() -> None:
    item = np.array([3, 3, 3, 4])
    location = np.array([1, 1, 2, 1])
    schedule = stockout_schedule(42, item, location, periods=520)
    assert schedule.shape == (4, 520)
    assert np.array_equal(schedule[0], schedule[1])
    assert schedule.any()


def test_about_a_third_of_pairs_ever_stock_out() -> None:
    pairs = np.arange(20_000)
    schedule = stockout_schedule(42, pairs, np.zeros_like(pairs), periods=156)
    prone = schedule.any(axis=1).mean()
    assert 0.2 < prone < 0.32
    assert 0.003 < schedule.mean() < 0.03


def test_every_series_of_a_pair_is_out_of_stock_together(truth: pa.Table) -> None:
    for key, states in _states_by_pair(truth).items():
        assert not ({"censored"} & states and set(SELLING) & states), key


def test_one_row_per_active_item_location_period(several_blocks: Path) -> None:
    inventory = _inventory(several_blocks)
    keys = [_key(r, "snapshot_date") for r in inventory.select([*PAIR, "snapshot_date"]).to_pylist()]
    assert len(keys) == len(set(keys))
    truth = pq.read_table(several_blocks / "truth/truth.parquet")
    active = truth.filter(pc.not_equal(truth["truth_state"], "inactive"))
    assert set(keys) == {_key(r, "period_start") for r in active.select([*PAIR, "period_start"]).to_pylist()}


def test_on_hand_is_zero_exactly_when_the_pair_is_out_of_stock(several_blocks: Path) -> None:
    truth = pq.read_table(several_blocks / "truth/truth.parquet")
    states = _states_by_pair(truth)
    for row in _inventory(several_blocks).to_pylist():
        pair_states = states[_key(row, "snapshot_date")]
        if row["on_hand"] == 0:
            assert not set(SELLING) & pair_states, row
        if "censored" in pair_states:
            assert row["on_hand"] == 0, row


def test_quantities_are_consistent(several_blocks: Path) -> None:
    inventory = _inventory(several_blocks)
    columns = {name: inventory[name].to_numpy() for name in ("on_hand", "in_transit", "allocated", "blocked")}
    assert all((values >= 0).all() for values in columns.values())
    assert (columns["allocated"] + columns["blocked"] <= columns["on_hand"]).all()
    assert (columns["on_hand"] == 0).any() and (columns["on_hand"] > 0).any()


def test_a_stockout_is_followed_by_stock_in_transit() -> None:
    master = build_master_data(2_000, 156, 42)
    schedule = stockout_schedule(42, master.series_item, master.series_location, periods=156)
    ends = schedule[:, :-1] & ~schedule[:, 1:]
    arriving = in_transit_after_stockout(schedule)
    assert ends.any()
    assert arriving[:, 1:][ends].all()


def test_zero_stock_and_low_sales_find_the_censored_periods(truth: pa.Table, tiny: Path) -> None:
    inventory = _inventory(tiny)
    empty = {_key(r, "snapshot_date") for r in inventory.filter(pc.equal(inventory["on_hand"], 0)).to_pylist()}
    rows = truth.filter(pc.is_in(truth["truth_state"], pa.array(("observed", "recorded_zero", "censored"))))
    by_series: dict[tuple[object, ...], list[dict[str, object]]] = defaultdict(list)
    for row in rows.to_pylist():
        by_series[(row["item_code"], row["location_code"], row["customer_code"], row["channel_code"])].append(row)

    found = censored = flagged_wrongly = 0
    for series_rows in by_series.values():
        selling = [int(r["recorded_quantity"]) for r in series_rows if r["truth_state"] != "censored"]
        expected = float(np.median(selling)) if selling else 0.0
        for row in series_rows:
            flagged = _key(row, "period_start") in empty and int(row["recorded_quantity"]) <= expected
            is_censored = row["truth_state"] == "censored"
            censored += is_censored
            found += flagged and is_censored
            flagged_wrongly += flagged and not is_censored
    assert censored > 0
    assert found / censored >= 0.9
    assert flagged_wrongly == 0


def test_erp_stock_extract_maps_to_the_canonical_file(tiny: Path) -> None:
    types = {"B2_XDATA": pa.string(), "B2_LOCAL": pa.string()}
    stock = pacsv.read_csv(tiny / "erp/SB2.csv", convert_options=pacsv.ConvertOptions(column_types=types))
    assert set(stock["B2_LOCAL"].to_pylist()) == {"01"}
    erp = {
        (r["B2_COD"], r["B2_FILIAL"], r["B2_XDATA"]): (r["B2_QATU"], r["B2_SALPEDI"], r["B2_RESERVA"], r["B2_XBLOQ"])
        for r in stock.to_pylist()
    }
    canonical = {
        (r["item_code"], r["location_code"], r["snapshot_date"].strftime("%Y%m%d")): (
            r["on_hand"],
            r["in_transit"],
            r["allocated"],
            r["blocked"],
        )
        for r in _inventory(tiny).to_pylist()
    }
    assert erp == canonical


def test_snapshot_dates_are_period_starts(tiny: Path, truth: pa.Table) -> None:
    dates = set(_inventory(tiny)["snapshot_date"].to_pylist())
    assert dates <= set(truth["period_start"].to_pylist())
    assert all(isinstance(d, date) and d.weekday() == 0 for d in dates)
