"""Benchmark datasets on disk: download or generate them, check them against the manifest, build the panel.

The panel is the demand as a customer would upload it (recorded quantities, canonical format), one row per
series of item × location × customer × channel, over every period of the calendar from the first to the
last. Periods without a row count as zero, even a period with no row in any series, so seasonal lags stay
aligned. Censored periods (stockouts) count at their recorded quantity, in training and in the test window
alike: cleansing and imputation are not part of the harness (#24), so a model is scored on the same raw
input it gets today.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Protocol

import numpy as np
import polars as pl

from horizon.benchmarks.manifest import Dataset
from horizon.core.platform.object_storage import ObjectAccessDenied, ObjectNotFound, ObjectStorage, ObjectStorageError
from horizon.core.settings import LOCAL_BENCHMARK_LAKE_USER, load_settings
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


class Storage(Protocol):
    """What the loader needs of `horizon.core.platform.object_storage.ObjectStorage` (ADR-0017)."""

    @property
    def bucket(self) -> str: ...

    async def download(self, key: str, path: Path) -> str: ...

    def close(self) -> None: ...


OpenStorage = Callable[[], Storage]


def open_lake() -> Storage:
    """The configured bucket, as the benchmark identity: it may read only `benchmarks/public/`
    (infra/lake/policies/benchmark.json), never a tenant prefix. Locally that is the stack's
    `horizon-benchmark` user; elsewhere `HORIZON_S3_*` carry the environment's benchmark key."""
    return ObjectStorage.from_settings(load_settings(local_lake_user=LOCAL_BENCHMARK_LAKE_USER))


@dataclass(frozen=True, slots=True)
class Panel:
    periods: list[date]
    quantity: Matrix  # (series, periods)
    price: Matrix  # (series,): value of one unit, for value-weighted WAPE
    keys: dict[str, list[str]]  # by grain key, the code of each series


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
    return _listing_sha256({name: sha256_file(directory / name) for name in PINNED_FILES})


def _listing_sha256(digests: dict[str, str]) -> str:
    listing = "".join(f"{digests[name]}  {name}\n" for name in PINNED_FILES)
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


def _stored_files(dataset: Dataset, data_dir: Path, open_storage: OpenStorage) -> Path:
    """Download the pinned files under the entry's prefix once; download again if the local copy does not
    match. Data that does not match the manifest stops the run and never reaches the dataset's directory.

    The files are downloaded into a staging directory of this run, a part at a time so memory stays flat
    whatever their size, hashed as they arrive (no second read)
    and moved into place only once they match: runs that share a data directory never see each other's
    partial files, and a failed download leaves the copy that was there.

    The prefix is read from the bucket object storage is configured for: the `uri` names the local stack's
    bucket, and each environment holds the same files under the same prefix in its own lake bucket. The
    pinned sha256, not the bucket name, says whether they are the right files."""
    assert dataset.uri is not None
    directory = data_dir / "datasets" / dataset.name
    if dataset_sha256(directory) == dataset.sha256:
        return directory
    prefix = dataset.uri.removeprefix("s3://").partition("/")[2]
    directory.parent.mkdir(parents=True, exist_ok=True)
    # Beside the target, so the final moves stay on one file system and are atomic.
    staging = Path(tempfile.mkdtemp(prefix=f".{dataset.name}-", dir=directory.parent))
    try:
        digests: dict[str, str] = {}
        storage = open_storage()
        try:
            for name in PINNED_FILES:
                path = staging / name
                path.parent.mkdir(parents=True, exist_ok=True)
                where = f"{dataset.name}: cannot read {name} under {prefix} in bucket {storage.bucket}"
                try:
                    digests[name] = asyncio.run(storage.download(prefix + name, path))  # straight to the file
                except ObjectNotFound:
                    raise ValueError(f"{dataset.name}: no {name} under {prefix} in bucket {storage.bucket}") from None
                except ObjectAccessDenied:
                    raise ValueError(f"{where}: access denied") from None
                except ObjectStorageError as error:
                    raise ValueError(f"{where}: {error}") from None
        finally:
            storage.close()
        actual = _listing_sha256(digests)
        if actual != dataset.sha256:
            raise DatasetMismatch(
                f"{dataset.name}: the files under {prefix} in bucket {storage.bucket} have sha256 {actual}, the "
                f"manifest pins {dataset.sha256}. If the data was replaced on purpose, update sha256 in "
                "benchmarks/datasets.toml."
            )
        for name in PINNED_FILES:
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging / name, target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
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


def load_panel(dataset: Dataset, data_dir: Path, open_storage: OpenStorage = open_lake) -> Panel:
    if dataset.source == "synthetic":
        directory = _synthetic_files(dataset, data_dir)
    else:
        directory = _stored_files(dataset, data_dir, open_storage)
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
        keys={key: series[key].to_list() for key in SERIES_KEYS},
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
