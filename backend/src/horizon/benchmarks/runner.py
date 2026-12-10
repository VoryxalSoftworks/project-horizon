"""Run every registered model on one dataset of the manifest and store the result.

The panel is the demand as a customer would upload it (recorded quantities, canonical format), one row per
series of item × location × customer × channel. Periods without a row count as zero and censored periods
(stockouts) count at their recorded quantity, in training and in the test window alike: cleansing and
imputation are not part of the harness (#24), so a model is scored on the same raw input it gets today.
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess  # noqa: S404  # git only, with fixed arguments
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import polars as pl

from horizon.benchmarks.manifest import Dataset, Manifest
from horizon.benchmarks.results import FORMAT_VERSION, ModelResult, Result, Split
from horizon.ml import metrics
from horizon.ml.baselines import Forecast, seasonal_naive
from horizon.ml.metrics import Matrix
from horizon.synthetic import resolve, write_dataset

QUANTILES = (0.1, 0.5, 0.9)
# The files the harness reads. The manifest's sha256 is the hash of their sha256sum listing, so every
# byte that reaches a metric is pinned.
DEMAND_FILE = "canonical/demand_history.csv"
ITEMS_FILE = "canonical/items.csv"
PINNED_FILES = (DEMAND_FILE, ITEMS_FILE)
SERIES_KEYS = ("item_code", "location_code", "customer_code", "channel_code")

Model = Callable[[Matrix, int, int, Sequence[float]], Forecast]


def _seasonal_naive(history: Matrix, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    return seasonal_naive(history, horizon=horizon, season_length=season_length, quantiles=quantiles)


# Every model the suite scores. A challenger is added here with its own name; seasonal naive stays.
MODELS: dict[str, Model] = {"seasonal_naive": _seasonal_naive}


class DatasetMismatch(ValueError):
    """The data on disk is not the data the manifest pins."""


@dataclass(frozen=True, slots=True)
class Panel:
    periods: list[date]
    quantity: Matrix  # (series, periods)
    price: Matrix  # (series,): value of one unit, for value-weighted WAPE


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for piece in iter(lambda: handle.read(1 << 20), b""):
            digest.update(piece)
    return digest.hexdigest()


def dataset_sha256(directory: Path) -> str | None:
    """sha256 of the `sha256sum` listing of PINNED_FILES; None if one is missing."""
    if not all((directory / name).is_file() for name in PINNED_FILES):
        return None
    listing = "".join(f"{_sha256(directory / name)}  {name}\n" for name in PINNED_FILES)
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


def load_panel(dataset: Dataset, data_dir: Path) -> Panel:
    if dataset.source != "synthetic":
        raise ValueError(f"{dataset.name}: datasets in object storage cannot be loaded yet (#159)")
    directory = _synthetic_files(dataset, data_dir)
    # Read the pinned CSV files themselves, with explicit types: codes stay text, never numbers.
    demand = pl.read_csv(
        directory / DEMAND_FILE,
        columns=["period_start", *SERIES_KEYS, "quantity"],
        schema_overrides={"period_start": pl.Date, "quantity": pl.Int64, **dict.fromkeys(SERIES_KEYS, pl.String)},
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
    periods = demand.select("period_start").unique().sort("period_start").with_row_index("column")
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


def _split(panel: Panel, dataset: Dataset) -> tuple[Matrix, Matrix]:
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


def _git(root: Path, *args: str) -> str | None:
    git = shutil.which("git")
    if git is None:
        return None
    done = subprocess.run([git, *args], cwd=root, capture_output=True, text=True, check=False)  # noqa: S603
    return done.stdout.strip() if done.returncode == 0 else None


def _host() -> dict[str, str | int]:
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpus": os.cpu_count() or 0,
        "numpy": np.__version__,
        "polars": pl.__version__,
    }


def run(manifest: Manifest, name: str, data_dir: Path) -> tuple[Result, Path]:
    """Score every model on one dataset, write the result file and return it with its path."""
    dataset = manifest.get(name)
    panel = load_panel(dataset, data_dir)
    history, actual = _split(panel, dataset)

    models: dict[str, ModelResult] = {}
    for model_name, model in MODELS.items():
        started = time.perf_counter()
        forecast = model(history, dataset.horizon, dataset.season_length, QUANTILES)
        seconds = time.perf_counter() - started
        scores = metrics.score(
            history,
            actual,
            forecast.point,
            forecast.quantiles,
            QUANTILES,
            weight=panel.price,
            season_length=dataset.season_length,
        )
        models[model_name] = ModelResult(metrics=scores, seconds=round(seconds, 6))

    # The repository the manifest is in, wherever the manifest sits inside it.
    root = Path(_git(manifest.path.resolve().parent, "rev-parse", "--show-toplevel") or manifest.root)
    commit = _git(root, "rev-parse", "HEAD") or "unknown"
    dirty = bool(_git(root, "status", "--porcelain")) if commit != "unknown" else False
    lock = root / "backend" / "uv.lock"
    result = Result(
        format_version=FORMAT_VERSION,
        dataset=dataset.name,
        dataset_sha256=dataset.sha256,
        entry_sha256=dataset.entry_sha256(),
        seed=dataset.seed,
        commit=commit,
        dirty=dirty,
        uv_lock_sha256=_sha256(lock) if lock.is_file() else None,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        host=_host(),
        split=Split(
            test_start=dataset.test_start.isoformat(),
            horizon=dataset.horizon,
            season_length=dataset.season_length,
            series=int(history.shape[0]),
            train_periods=int(history.shape[1]),
        ),
        quantiles=QUANTILES,
        models=models,
    )
    path = data_dir / "results" / dataset.name / f"{commit[:12]}{'-dirty' if dirty else ''}.json"
    result.write(path)
    return result, path
