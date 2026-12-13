"""The public M5 dataset as a benchmark dataset: one store's daily unit sales, summed to weeks.

Input: the files of the M5 Accuracy competition (`calendar.csv`, `sales_train_evaluation.csv`,
`sell_prices.csv`), CC BY 4.0 on Zenodo (doi:10.5281/zenodo.12636070). Output: the canonical pair the
harness reads (`canonical/demand_history.csv`, `canonical/items.csv`), ready to upload under the manifest
entry's prefix. The output is a function of the input files alone, so its sha256 can be pinned.

- Weeks start on Monday, as in the rest of Horizon; the partial weeks at either end are dropped.
- A series is one item in the store. It starts at the item's first sale: M5 records zeros before an item
  is on the shelf, which are not demand.
- The unit price, for value-weighted WAPE, is the item's mean `sell_price` in the store.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import polars as pl

from horizon.benchmarks.datasets import DEMAND_FILE, ITEMS_FILE, dataset_sha256

CUSTOMER = "ALL"  # M5 has no customers
CHANNEL = "STORE"
DEMAND_TYPE = "pos"  # point-of-sale unit sales


@dataclass(frozen=True, slots=True)
class Prepared:
    sha256: str  # for the manifest entry
    series: int
    first_period: date
    last_period: date


def _days(source: Path) -> pl.DataFrame:
    calendar = pl.read_csv(source / "calendar.csv", columns=["date", "d"], schema_overrides={"date": pl.Date})
    weeks = calendar.with_columns(period_start=pl.col("date").dt.truncate("1w"))  # Monday starts
    full = weeks.group_by("period_start").len().filter(pl.col("len") == 7).select("period_start")
    return weeks.join(full, on="period_start").select("d", "period_start")


def _sales(source: Path, store: str) -> pl.DataFrame:
    sales = pl.scan_csv(source / "sales_train_evaluation.csv").filter(pl.col("store_id") == store).collect()
    if sales.is_empty():
        raise ValueError(f"no store {store} in {source / 'sales_train_evaluation.csv'}")
    days = [name for name in sales.columns if name.startswith("d_")]
    return sales.select("item_id", *days).unpivot(index="item_id", on=days, variable_name="d", value_name="quantity")


def _prices(source: Path, store: str, items: pl.Series) -> pl.DataFrame:
    prices = (
        pl.scan_csv(source / "sell_prices.csv")
        .filter(pl.col("store_id") == store)
        .group_by("item_id")
        .agg(unit_price=pl.col("sell_price").mean().round(4))
        .collect()
    )
    found = pl.DataFrame({"item_id": items}).join(prices, on="item_id", how="left")
    missing = found.filter(pl.col("unit_price").is_null())["item_id"]
    if missing.len():
        raise ValueError(f"{missing.len()} item(s) have no sell_price in {store}, for example {missing[0]}")
    return found


def prepare(source: Path, out_dir: Path, *, store: str) -> Prepared:
    """Write the canonical pair for one M5 store into `out_dir` and return what the manifest pins."""
    weekly = (
        _sales(source, store)
        .join(_days(source), on="d")
        .group_by("item_id", "period_start")
        .agg(pl.col("quantity").sum().cast(pl.Int64))  # unit sales are whole
        .sort("item_id", "period_start")
    )
    first_sale = weekly.filter(pl.col("quantity") > 0).group_by("item_id").agg(first=pl.col("period_start").min())
    weekly = weekly.join(first_sale, on="item_id").filter(pl.col("period_start") >= pl.col("first"))
    items = weekly["item_id"].unique().sort()

    demand = weekly.select(
        "period_start",
        item_code="item_id",
        location_code=pl.lit(store),
        customer_code=pl.lit(CUSTOMER),
        channel_code=pl.lit(CHANNEL),
        demand_type=pl.lit(DEMAND_TYPE),
        quantity="quantity",
        value=pl.lit(None, pl.Float64),
        observation_state=pl.lit("observed"),
    )
    catalogue = _prices(source, store, items).select(
        item_code="item_id",
        description="item_id",
        uom=pl.lit("EA"),
        unit_cost=pl.lit(None, pl.Float64),
        unit_price="unit_price",
        lifecycle_status=pl.lit("active"),
    )

    for frame, name in ((demand, DEMAND_FILE), (catalogue, ITEMS_FILE)):
        path = out_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.write_csv(path, quote_style="non_numeric", float_precision=4, line_terminator="\n")
    sha256 = dataset_sha256(out_dir)
    assert sha256 is not None
    first, last = demand["period_start"].min(), demand["period_start"].max()
    assert isinstance(first, date) and isinstance(last, date)
    return Prepared(sha256=sha256, series=items.len(), first_period=first, last_period=last)
