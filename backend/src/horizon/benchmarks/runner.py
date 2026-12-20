"""Run every registered model on one dataset of the manifest and store the result."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess  # noqa: S404  # git only, with fixed arguments
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl
import pyarrow as pa

from horizon.benchmarks.datasets import OpenStorage, load_panel, open_lake, sha256_file, split
from horizon.benchmarks.manifest import Manifest
from horizon.benchmarks.results import FORMAT_VERSION, ModelResult, Result, Split
from horizon.ml import metrics
from horizon.ml.backtest import GlobalInputs
from horizon.ml.baselines import Forecast, seasonal_naive
from horizon.ml.challengers import ets, tsb
from horizon.ml.classification import classify
from horizon.ml.global_model import lgbm
from horizon.ml.metrics import Matrix
from horizon.ml.panel import MISSING, OBSERVED, Panel

QUANTILES = (0.1, 0.5, 0.9)
Model = Callable[[Matrix, int, int, Sequence[float]], Forecast]


def _seasonal_naive(history: Matrix, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    return seasonal_naive(history, horizon=horizon, season_length=season_length, quantiles=quantiles)


def _ets(history: Matrix, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    return ets(history, horizon=horizon, season_length=season_length, quantiles=quantiles)


def _tsb(history: Matrix, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    return tsb(history, horizon=horizon, season_length=season_length, quantiles=quantiles)


def _lgbm(history: Matrix, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """The global model with the demand classes and without a calendar: the datasets have no events."""
    known = np.isfinite(history)
    periods = np.arange(history.shape[1]).astype("datetime64[W]").astype("datetime64[D]")
    series = pa.table({"series": np.arange(len(history))})
    state = np.where(known, OBSERVED, MISSING).astype(np.int8)
    classes = classify(Panel(series, "week", periods, history, state)).code
    inputs = GlobalInputs(classes, None, history.shape[1])
    return lgbm(history, horizon=horizon, season_length=season_length, quantiles=quantiles, inputs=inputs)


# Every model the suite scores. A challenger is added here with its own name; seasonal naive stays.
MODELS: dict[str, Model] = {"seasonal_naive": _seasonal_naive, "ets": _ets, "tsb": _tsb, "lgbm": _lgbm}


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


def run(manifest: Manifest, name: str, data_dir: Path, open_storage: OpenStorage = open_lake) -> tuple[Result, Path]:
    """Score every model on one dataset, write the result file and return it with its path.

    `open_storage` is called only for a dataset in object storage that is not on disk yet."""
    dataset = manifest.get(name)
    panel = load_panel(dataset, data_dir, open_storage)
    history, actual = split(panel, dataset)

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
        uv_lock_sha256=sha256_file(lock) if lock.is_file() else None,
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
