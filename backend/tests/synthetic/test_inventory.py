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
from horizon.synthetic.periods import build_calendar
from horizon.synthetic.profiles import RNG_BLOCK

PAIR = ("item_code", "location_code")
SELLING = ("observed", "recorded_zero")  # the extract holds the full demand


SEVERAL = {"series": 600, "years": 1}  # three RNG blocks


@pytest.fixture(scope="module")
def several_blocks(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("several_blocks")
    write_dataset(resolve("tiny", **SEVERAL), out)
    return out


def _schedule_by_key() -> dict[tuple[object, object, object], bool]:
    """The stockout schedule of every pair of the several_blocks dataset, keyed by codes and date."""
    starts = build_calendar("week", SEVERAL["years"]).starts
    master = build_master_data(SEVERAL["series"], len(starts), 42)
    owners = np.flatnonzero(master.pair_owner)
    item, location = master.series_item[owners], master.series_location[owners]
    schedule = stockout_schedule(42, item, location, periods=len(starts))
    return {
        (master.item_codes[i], master.location_codes[loc], starts[t]): bool(schedule[p, t])
        for p, (i, loc) in enumerate(zip(item, location, strict=True))
        for t in range(len(starts))
    }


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


def test_the_dataset_has_pairs_split_across_blocks() -> None:
    master = build_master_data(SEVERAL["series"], 52, 42)
    pair = master.series_item * len(master.locations.codes) + master.series_location
    block = np.arange(SEVERAL["series"]) // RNG_BLOCK
    assert any(len(set(block[pair == p])) > 1 for p in np.unique(pair))


def test_every_series_of_a_pair_is_out_of_stock_together(several_blocks: Path) -> None:
    truth = pq.read_table(several_blocks / "truth/truth.parquet")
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
    schedule = _schedule_by_key()
    rows = _inventory(several_blocks).to_pylist()
    assert any(row["on_hand"] == 0 for row in rows)
    for row in rows:
        assert (row["on_hand"] == 0) == schedule[_key(row, "snapshot_date")], row


def test_censored_periods_are_stockout_periods(several_blocks: Path) -> None:
    truth = pq.read_table(several_blocks / "truth/truth.parquet")
    schedule = _schedule_by_key()
    for key, states in _states_by_pair(truth).items():
        if "censored" in states:
            assert schedule[key], key
        if schedule.get(key):
            assert not set(SELLING) & states, key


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


def _detect(rows: list[dict[str, object]], empty: set[tuple[object, ...]]) -> set[tuple[object, ...]]:
    """04-forecasting-engine §4: zero stock on hand and sales below the series' usual level.

    rows: one per series-period in the extract, with keys "series", "pair_period" and "quantity".
    Returns the series-period keys flagged as censored.
    """
    by_series: dict[object, list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        by_series[row["series"]].append(row)
    flagged: set[tuple[object, ...]] = set()
    for series, series_rows in by_series.items():
        stocked = [int(str(r["quantity"])) for r in series_rows if r["pair_period"] not in empty]
        expected = float(np.median(stocked)) if stocked else 0.0
        for row in series_rows:
            if row["pair_period"] in empty and int(str(row["quantity"])) <= expected:
                flagged.add((series, row["pair_period"]))
    return flagged


def _censored(truth: pa.Table) -> set[tuple[object, ...]]:
    rows = truth.filter(pc.equal(truth["truth_state"], "censored")).to_pylist()
    return {
        ((r["item_code"], r["location_code"], r["customer_code"], r["channel_code"]), _key(r, "period_start"))
        for r in rows
    }


def _assert_finds_the_censored(flagged: set[tuple[object, ...]], censored: set[tuple[object, ...]]) -> None:
    assert censored
    assert len(flagged & censored) / len(censored) >= 0.9
    assert flagged <= censored


def test_zero_stock_and_low_sales_find_the_censored_periods(truth: pa.Table, tiny: Path) -> None:
    inventory = _inventory(tiny)
    empty = {_key(r, "snapshot_date") for r in inventory.filter(pc.equal(inventory["on_hand"], 0)).to_pylist()}
    rows = truth.filter(pc.is_in(truth["truth_state"], pa.array(("observed", "recorded_zero", "censored"))))
    extract = [
        {
            "series": (r["item_code"], r["location_code"], r["customer_code"], r["channel_code"]),
            "pair_period": _key(r, "period_start"),
            "quantity": r["recorded_quantity"],
        }
        for r in rows.to_pylist()
    ]
    _assert_finds_the_censored(_detect(extract, empty), _censored(truth))


def test_the_erp_extract_alone_finds_the_censored_periods(truth: pa.Table, tiny: Path) -> None:
    # SD2 does not flag stockouts; SB2 balances are all the detection gets.
    text = pa.string()
    sales = pacsv.read_csv(
        tiny / "erp/SD2.csv",
        convert_options=pacsv.ConvertOptions(column_types={"D2_EMISSAO": text, "D2_LOJA": text}),
    )
    stock = pacsv.read_csv(
        tiny / "erp/SB2.csv",
        convert_options=pacsv.ConvertOptions(column_types={"B2_XDATA": text, "B2_LOCAL": text}),
    )

    def when(yyyymmdd: str) -> date:
        return date(int(yyyymmdd[:4]), int(yyyymmdd[4:6]), int(yyyymmdd[6:]))

    empty = {(r["B2_COD"], r["B2_FILIAL"], when(r["B2_XDATA"])) for r in stock.to_pylist() if r["B2_QATU"] == 0}
    extract = [
        {
            "series": (r["D2_COD"], r["D2_FILIAL"], r["D2_CLIENTE"], r["D2_XCANAL"]),
            "pair_period": (r["D2_COD"], r["D2_FILIAL"], when(r["D2_EMISSAO"])),
            "quantity": r["D2_QUANT"],
        }
        for r in sales.to_pylist()
    ]
    _assert_finds_the_censored(_detect(extract, empty), _censored(truth))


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
