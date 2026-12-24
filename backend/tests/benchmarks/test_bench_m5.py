"""Turning the public M5 files into the harness's canonical pair, on a small M5-shaped fixture."""

from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from horizon.benchmarks.__main__ import main
from horizon.benchmarks.datasets import DEMAND_FILE, ITEMS_FILE, dataset_sha256
from horizon.benchmarks.m5 import prepare

FIRST_DAY = date(2011, 1, 29)  # a Saturday, as in M5
DAYS = 17  # Saturday 29 Jan to Monday 14 Feb: one partial week at each end, two full weeks between


def m5_files(directory: Path) -> Path:
    """Three items in two stores; FOODS_1_002 sells nothing before the second full week."""
    directory.mkdir()
    days = [FIRST_DAY + timedelta(days=i) for i in range(DAYS)]
    pl.DataFrame(
        {
            "date": [day.isoformat() for day in days],
            "wm_yr_wk": [11101 + i // 7 for i in range(DAYS)],
            "d": [f"d_{i + 1}" for i in range(DAYS)],
        }
    ).write_csv(directory / "calendar.csv")
    rows = {
        ("FOODS_1_001", "CA_1"): [1] * DAYS,
        ("FOODS_1_002", "CA_1"): [0] * 9 + [2] * (DAYS - 9),
        ("FOODS_1_001", "TX_1"): [5] * DAYS,
        ("FOODS_1_003", "CA_1"): [0] * DAYS,
    }
    sales = pl.DataFrame(
        {
            "id": [f"{item}_{store}_evaluation" for item, store in rows],
            "item_id": [item for item, _ in rows],
            "dept_id": ["FOODS_1"] * len(rows),
            "cat_id": ["FOODS"] * len(rows),
            "store_id": [store for _, store in rows],
            "state_id": [store[:2] for _, store in rows],
            **{f"d_{i + 1}": [quantities[i] for quantities in rows.values()] for i in range(DAYS)},
        }
    )
    sales.write_csv(directory / "sales_train_evaluation.csv")
    pl.DataFrame(
        {
            "store_id": ["CA_1", "CA_1", "CA_1", "TX_1"],
            "item_id": ["FOODS_1_001", "FOODS_1_001", "FOODS_1_002", "FOODS_1_001"],
            "wm_yr_wk": [11101, 11102, 11102, 11101],
            "sell_price": [2.0, 3.0, 1.25, 9.0],
        }
    ).write_csv(directory / "sell_prices.csv")
    return directory


@pytest.fixture
def source(tmp_path: Path) -> Path:
    return m5_files(tmp_path / "m5")


def test_daily_sales_become_monday_weeks_of_one_store(source: Path, tmp_path: Path) -> None:
    summary = prepare(source, tmp_path / "out", store="CA_1")
    demand = pl.read_csv(tmp_path / "out" / DEMAND_FILE, try_parse_dates=True)
    assert demand.columns == [
        "period_start",
        "item_code",
        "location_code",
        "customer_code",
        "channel_code",
        "demand_type",
        "quantity",
        "value",
        "observation_state",
    ]
    # Only the two full weeks; FOODS_1_002 starts at its first sale.
    assert demand.select("period_start", "item_code", "quantity").rows() == [
        (date(2011, 1, 31), "FOODS_1_001", 7),
        (date(2011, 2, 7), "FOODS_1_001", 7),
        (date(2011, 2, 7), "FOODS_1_002", 14),
    ]
    assert set(demand["location_code"]) == {"CA_1"} and set(demand["demand_type"]) == {"pos"}
    assert set(demand["observation_state"]) == {"observed"}
    assert (summary.series, summary.never_sold) == (2, 1)
    assert (summary.first_period, summary.last_period) == (date(2011, 1, 31), date(2011, 2, 7))


def test_all_stores_make_a_series_of_each_item_in_each(source: Path, tmp_path: Path) -> None:
    summary = prepare(source, tmp_path / "out", store="ALL")
    demand = pl.read_csv(tmp_path / "out" / DEMAND_FILE, try_parse_dates=True)
    assert demand.select("item_code", "location_code", "quantity").rows() == [
        ("FOODS_1_001", "CA_1", 7),
        ("FOODS_1_001", "CA_1", 7),
        ("FOODS_1_001", "TX_1", 35),
        ("FOODS_1_001", "TX_1", 35),
        ("FOODS_1_002", "CA_1", 14),
    ]
    assert (summary.series, summary.never_sold) == (3, 1)
    prices = pl.read_csv(tmp_path / "out" / ITEMS_FILE).select("item_code", "unit_price").rows()
    assert prices == [("FOODS_1_001", 4.6667), ("FOODS_1_002", 1.25)]  # one row per item: the mean of the stores


def test_unit_price_is_the_items_mean_price_in_the_store(source: Path, tmp_path: Path) -> None:
    prepare(source, tmp_path / "out", store="CA_1")
    items = pl.read_csv(tmp_path / "out" / ITEMS_FILE)
    assert items.select("item_code", "unit_price").rows() == [("FOODS_1_001", 2.5), ("FOODS_1_002", 1.25)]


def test_the_same_files_give_the_same_bytes(source: Path, tmp_path: Path) -> None:
    first = prepare(source, tmp_path / "a", store="CA_1")
    second = prepare(source, tmp_path / "b", store="CA_1")
    assert first.sha256 == second.sha256 == dataset_sha256(tmp_path / "a")
    for name in (DEMAND_FILE, ITEMS_FILE):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()


def test_an_unknown_store_is_refused(source: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no store WI_9"):
        prepare(source, tmp_path / "out", store="WI_9")


def test_an_item_without_a_price_is_refused(source: Path, tmp_path: Path) -> None:
    prices = source / "sell_prices.csv"
    prices.write_text("\n".join(line for line in prices.read_text().splitlines() if "FOODS_1_002" not in line) + "\n")
    with pytest.raises(ValueError, match="FOODS_1_002"):
        prepare(source, tmp_path / "out", store="CA_1")


def test_the_command_prints_the_sha256_to_pin(source: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["prepare-m5", str(source), str(tmp_path / "out"), "--store", "CA_1"]) == 0
    out = capsys.readouterr().out
    assert "CA_1: 2 series (1 items never sold, left out)" in out
    assert f'sha256 = "{dataset_sha256(tmp_path / "out")}"' in out


def test_the_command_reports_an_unknown_store(source: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["prepare-m5", str(source), str(tmp_path / "out"), "--store", "WI_9"]) == 2
    assert "no store WI_9" in capsys.readouterr().err
