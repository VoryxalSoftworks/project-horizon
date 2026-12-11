"""Benchmark datasets on disk: fetch or generate them, check them against the manifest, build the panel.

The panel is the demand as a customer would upload it (recorded quantities, canonical format), one row per
series of item × location × customer × channel, over every period of the calendar from the first to the
last. Periods without a row count as zero, even a period with no row in any series, so seasonal lags stay
aligned. Censored periods (stockouts) count at their recorded quantity, in training and in the test window
alike: cleansing and imputation are not part of the harness (#24), so a model is scored on the same raw
input it gets today.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np
import polars as pl

from horizon.benchmarks.manifest import Dataset
from horizon.ml.metrics import Matrix
from horizon.synthetic import resolve, write_dataset

# The files the harness reads. The manifest's sha256 is the hash of their sha256sum listing, so every
# byte that reaches a metric is pinned.
DEMAND_FILE = "canonical/demand_history.csv"
ITEMS_FILE = "canonical/items.csv"
PINNED_FILES = (DEMAND_FILE, ITEMS_FILE)
SERIES_KEYS = ("item_code", "location_code", "customer_code", "channel_code")


class DatasetMismatch(ValueError):
    """The data on disk is not the data the manifest pins."""


@dataclass(frozen=True, slots=True)
class Panel:
    periods: list[date]
    quantity: Matrix  # (series, periods)
    price: Matrix  # (series,): value of one unit, for value-weighted WAPE


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for piece in iter(lambda: handle.read(1 << 20), b""):
            digest.update(piece)
    return digest.hexdigest()


def dataset_sha256(directory: Path) -> str | None:
    """sha256 of the `sha256sum` listing of PINNED_FILES; None if one is missing."""
    if not all((directory / name).is_file() for name in PINNED_FILES):
        return None
    listing = "".join(f"{sha256_file(directory / name)}  {name}\n" for name in PINNED_FILES)
    return hashlib.sha256(listing.encode()).hexdigest()


def _synthetic_files(dataset: Dataset, data_dir: Path) -> Path:
    """Generate the dataset once into the cache; regenerate if the cached copy does not match."""
    assert dataset.profile is not None and dataset.bucket is not None
    directory = data_dir / "datasets" / dataset.name
    complete = (directory / "manifest.json").is_file()
    if not complete or dataset_sha256(directory) != dataset.sha256:
        profile = resolve(dataset.profile, seed=dataset.seed, bucket=dataset.bucket)
        write_dataset(profile, directory, overwrite=True)
    actual = dataset_sha256(directory)
    if actual != dataset.sha256:
        raise DatasetMismatch(
            f"{dataset.name}: the data has sha256 {actual}, the manifest pins {dataset.sha256}. "
            "The generator changed its output: if that is intended, update sha256 in benchmarks/datasets.toml."
        )
    return directory


_STEP = {"week": "1w", "month": "1mo"}


def _calendar(demand: pl.DataFrame, dataset: Dataset) -> pl.DataFrame:
    """Every period from the first to the last, with its column index; refuses dates off the calendar."""
    assert dataset.bucket is not None
    seen = demand.select("period_start").unique()
    first, last = seen["period_start"].min(), seen["period_start"].max()
    assert isinstance(first, date) and isinstance(last, date)
    periods = pl.DataFrame({"period_start": pl.date_range(first, last, _STEP[dataset.bucket], eager=True)})
    off = seen.join(periods, on="period_start", how="anti")
    if off.height:
        raise ValueError(
            f"{dataset.name}: {off.height} period_start value(s) are not {dataset.bucket} starts, "
            f"for example {off['period_start'][0]}"
        )
    return periods.with_row_index("column")


def load_panel(dataset: Dataset, data_dir: Path) -> Panel:
    if dataset.source != "synthetic":
        raise ValueError(f"{dataset.name}: datasets in object storage cannot be loaded yet (#159)")
    directory = _synthetic_files(dataset, data_dir)
    # Read the pinned CSV files themselves, with explicit types: codes stay text, never numbers.
    demand = pl.read_csv(
        directory / DEMAND_FILE,
        columns=["period_start", *SERIES_KEYS, "quantity"],
        schema_overrides={"period_start": pl.Date, "quantity": pl.Float64, **dict.fromkeys(SERIES_KEYS, pl.String)},
    )
    prices = pl.read_csv(
        directory / ITEMS_FILE,
        columns=["item_code", "unit_price"],
        schema_overrides={"item_code": pl.String, "unit_price": pl.Float64},
    )

    series = (
        demand.select(SERIES_KEYS)
        .unique()
        .sort(SERIES_KEYS)
        .with_row_index("row")
        .join(prices, on="item_code", how="left")
        .sort("row")
    )
    if series["unit_price"].null_count():
        raise ValueError(f"{dataset.name}: some items have no unit_price")
    periods = _calendar(demand, dataset)
    cells = demand.join(series.select(*SERIES_KEYS, "row"), on=list(SERIES_KEYS)).join(periods, on="period_start")
    if cells.select("row", "column").is_duplicated().any():
        raise ValueError(f"{dataset.name}: the demand file has more than one row for a series and period")

    quantity = np.zeros((series.height, periods.height))
    quantity[cells["row"].to_numpy(), cells["column"].to_numpy()] = cells["quantity"].to_numpy()
    return Panel(
        periods=periods["period_start"].to_list(),
        quantity=quantity,
        price=series["unit_price"].to_numpy().astype(np.float64),
    )


def split(panel: Panel, dataset: Dataset) -> tuple[Matrix, Matrix]:
    if dataset.test_start not in panel.periods:
        raise ValueError(f"{dataset.name}: test_start {dataset.test_start} is not a period of the data")
    start = panel.periods.index(dataset.test_start)
    if start == 0:
        raise ValueError(f"{dataset.name}: test_start {dataset.test_start} leaves no training periods")
    if start + dataset.horizon > len(panel.periods):
        raise ValueError(
            f"{dataset.name}: the test window ({dataset.horizon} periods from {dataset.test_start}) runs past "
            f"the last period of the data ({panel.periods[-1]})"
        )
    return panel.quantity[:, :start], panel.quantity[:, start : start + dataset.horizon]
