"""The public M5 dataset as a benchmark dataset: the daily unit sales of one store or of all ten, summed to weeks.

Input: the files of the M5 Accuracy competition (`calendar.csv`, `sales_train_evaluation.csv`,
`sell_prices.csv`), CC BY 4.0 on Zenodo (doi:10.5281/zenodo.12636070). Output: the canonical pair the
harness reads (`canonical/demand_history.csv`, `canonical/items.csv`), ready to upload under the manifest
entry's prefix. The output is a function of the input files alone, so its sha256 can be pinned.

- Weeks start on Monday, as in the rest of Horizon; the partial weeks at either end are dropped.
- A series is one item in one store. It starts at the item's first sale: M5 records zeros before an item
  is on the shelf, which are not demand.
- The unit price, for value-weighted WAPE, is the item's mean `sell_price` in the store (in all of them for the ten),
  averaged in whole cents and written with four decimals by polars (the version in `backend/uv.lock`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import polars as pl

from horizon.benchmarks.datasets import DEMAND_FILE, ITEMS_FILE, dataset_sha256

ALL_STORES = "ALL"
CUSTOMER = "ALL"  # M5 has no customers
CHANNEL = "STORE"
SERIES = ["item_id", "store_id"]
DEMAND_TYPE = "pos"  # point-of-sale unit sales


@dataclass(frozen=True, slots=True)
class Prepared:
    sha256: str  # for the manifest entry
    series: int
    never_sold: int  # items of the store with no sale in a full week: no series, so not in the files
    first_period: date
    last_period: date


def _days(source: Path) -> pl.LazyFrame:
    """Each M5 day (`d_1`, ...) with the Monday that starts its week, for full weeks only."""
    calendar = pl.scan_csv(source / "calendar.csv", schema_overrides={"date": pl.Date}).select("date", "d")
    weeks = calendar.with_columns(period_start=pl.col("date").dt.truncate("1w"))  # Monday starts
    full = weeks.group_by("period_start").len().filter(pl.col("len") == 7).select("period_start")
    return weeks.join(full, on="period_start").select("d", "period_start")


def _in(store: str) -> pl.Expr:
    return pl.lit(True) if store == ALL_STORES else pl.col("store_id") == store  # noqa: FBT003 - a literal column


def _weekly(source: Path, store: str) -> pl.DataFrame:
    """Unit sales per item, store and week, lazily: the wide file (one column per day, ~2 000) is
    read and turned into rows without holding the whole of it, so a larger store or all of M5 fits."""
    path = source / "sales_train_evaluation.csv"
    days = [name for name in pl.scan_csv(path).collect_schema().names() if name.startswith("d_")]
    weekly = (
        pl.scan_csv(path, schema_overrides=dict.fromkeys(days, pl.Int32))  # daily unit sales fit in 32 bits
        .filter(_in(store))
        .select("item_id", "store_id", *days)
        .unpivot(index=["item_id", "store_id"], on=days, variable_name="d", value_name="quantity")
        .join(_days(source), on="d")
        .group_by("item_id", "store_id", "period_start")
        .agg(pl.col("quantity").sum().cast(pl.Int64))  # unit sales are whole
        .collect(engine="streaming")
    )
    if weekly.is_empty():
        raise ValueError(f"no store {store} in {path}")
    return weekly


def _prices(source: Path, store: str, items: pl.Series) -> pl.DataFrame:
    prices = (
        pl.scan_csv(source / "sell_prices.csv")
        .filter(_in(store))
        .group_by("item_id")
        # In whole cents (M5 prices have two decimals): an integer sum is the same in any order, a float
        # sum over parallel chunks is not, and the pinned sha256 needs the same bytes every run.
        .agg(cents=(pl.col("sell_price") * 100).round(0).cast(pl.Int64).sum(), weeks=pl.len())
        .select("item_id", unit_price=(pl.col("cents") / pl.col("weeks") / 100).round(4))
        .collect(engine="streaming")
    )
    found = pl.DataFrame({"item_id": items}).join(prices, on="item_id", how="left")
    missing = found.filter(pl.col("unit_price").is_null())["item_id"]
    if missing.len():
        raise ValueError(f"{missing.len()} item(s) have no sell_price in {store}, for example {missing[0]}")
    return found


def prepare(source: Path, out_dir: Path, *, store: str) -> Prepared:
    """Write the canonical pair for one M5 store, or `ALL_STORES`, into `out_dir` and return what the manifest pins."""
    weekly = _weekly(source, store)
    first_sale = weekly.filter(pl.col("quantity") > 0).group_by(SERIES).agg(first=pl.col("period_start").min())
    listed = weekly.select(SERIES).n_unique()
    # Joins do not keep row order: sort, so the same input always gives the same bytes.
    weekly = (
        weekly.join(first_sale, on=SERIES)
        .filter(pl.col("period_start") >= pl.col("first"))
        .sort(*SERIES, "period_start")
    )
    items, series = weekly["item_id"].unique().sort(), weekly.select(SERIES).n_unique()

    demand = weekly.select(
        "period_start",
        item_code="item_id",
        location_code="store_id",
        customer_code=pl.lit(CUSTOMER),
        channel_code=pl.lit(CHANNEL),
        demand_type=pl.lit(DEMAND_TYPE),
        quantity="quantity",
        value=pl.lit(None, pl.Float64),
        observation_state=pl.lit("observed"),
    )
    catalogue = (
        _prices(source, store, items)
        .sort("item_id")
        .select(
            item_code="item_id",
            description="item_id",
            uom=pl.lit("EA"),
            unit_cost=pl.lit(None, pl.Float64),
            unit_price="unit_price",
            lifecycle_status=pl.lit("active"),
        )
    )

    for frame, name in ((demand, DEMAND_FILE), (catalogue, ITEMS_FILE)):
        path = out_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.write_csv(path, quote_style="non_numeric", float_precision=4, line_terminator="\n")
    sha256 = dataset_sha256(out_dir)
    assert sha256 is not None
    first, last = demand["period_start"].min(), demand["period_start"].max()
    assert isinstance(first, date) and isinstance(last, date)
    return Prepared(sha256=sha256, series=series, never_sold=listed - series, first_period=first, last_period=last)
