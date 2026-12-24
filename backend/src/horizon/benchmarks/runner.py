"""Run every registered model on one dataset of the manifest and store the result."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess  # noqa: S404  # git only, with fixed arguments
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl
import pyarrow as pa

from horizon.benchmarks.chosen import Level, forecast_chosen, levels_of
from horizon.benchmarks.datasets import OpenStorage, load_panel, open_lake, sha256_file, split
from horizon.benchmarks.manifest import Manifest
from horizon.benchmarks.results import FORMAT_VERSION, INTERMITTENT_PREFIX, Coverage, ModelResult, Result, Split
from horizon.ml import metrics
from horizon.ml.backtest import CHOSEN, AnyModel, GlobalInputs, GlobalModel
from horizon.ml.baselines import Forecast, seasonal_naive
from horizon.ml.challengers import CHALLENGERS
from horizon.ml.challengers import MODELS as ALL
from horizon.ml.classification import INTERMITTENT, LUMPY, classify
from horizon.ml.global_model import lgbm
from horizon.ml.metrics import Matrix
from horizon.ml.panel import MISSING, OBSERVED, Panel

QUANTILES = (0.1, 0.5, 0.9)
Model = Callable[[Matrix, int, int, Sequence[float]], Forecast]


def _seasonal_naive(history: Matrix, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    return seasonal_naive(history, horizon=horizon, season_length=season_length, quantiles=quantiles)


def _intermittent(history: Matrix) -> np.ndarray:
    """Which series are intermittent or lumpy in the training window (04-forecasting-engine §3). A period
    before a series' first sale is not yet launched, so it counts as unknown, not as a period without demand."""
    started = np.maximum.accumulate(history > 0, axis=1)
    state = np.where(started, OBSERVED, MISSING).astype(np.int8)
    count, periods = history.shape
    # Classification reads only the quantities and their states.
    periods_axis = np.zeros(periods, dtype="datetime64[D]")
    panel = Panel(pa.table({"row": np.arange(count)}), "week", periods_axis, history, state)
    return np.isin(classify(panel).code, (INTERMITTENT, LUMPY))


def _lgbm(history: Matrix, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """The global model with the demand classes and without a calendar: the datasets have no events."""
    known = np.isfinite(history)
    periods = np.arange(history.shape[1]).astype("datetime64[W]").astype("datetime64[D]")
    series = pa.table({"series": np.arange(len(history))})
    state = np.where(known, OBSERVED, MISSING).astype(np.int8)
    classes = classify(Panel(series, "week", periods, history, state)).code
    inputs = GlobalInputs(classes, None, history.shape[1])
    return lgbm(history, horizon=horizon, season_length=season_length, quantiles=quantiles, inputs=inputs)


def _scored(model: AnyModel) -> Model:
    if isinstance(model, GlobalModel):  # the only one so far, with the inputs the datasets can give it
        return _lgbm

    def run(history: Matrix, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
        return model(history, horizon=horizon, season_length=season_length, quantiles=quantiles)

    return run


# What the suite scores: seasonal naive and every challenger the forecast runs compete with, and on request
# the models a run may name besides them (AutoARIMA, which costs too much to score on every change).
MODELS: dict[str, Model] = {"seasonal_naive": _seasonal_naive, **{n: _scored(m) for n, m in CHALLENGERS.items()}}
ALL_MODELS: dict[str, Model] = {**MODELS, **{n: _scored(m) for n, m in ALL.items() if n not in MODELS}}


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


def pretrained(name: str, directory: Path) -> Model:
    """A pretrained model of `horizon.ml.foundation.PRETRAINED` whose files are in `directory`; they are checked
    against the pinned SHA-256 before they are loaded. Needs the `foundation` group."""
    from horizon.ml.foundation import PRETRAINED  # noqa: PLC0415 - torch loads only when one is scored
    from horizon.ml.foundation.chronos import Pretrained  # noqa: PLC0415

    model = Pretrained(PRETRAINED[name], directory)

    def forecast(history: Matrix, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
        return model(history, horizon=horizon, season_length=season_length, quantiles=quantiles)

    return forecast


def run(
    manifest: Manifest,
    name: str,
    data_dir: Path,
    open_storage: OpenStorage = open_lake,
    *,
    every_model: bool = False,
    extra: Mapping[str, Model] | None = None,
    chosen: bool = False,
) -> tuple[Result, Path]:
    """Score every model, and the `extra` ones, on one dataset; write the result file and return it with its path.

    `open_storage` is called only for a dataset in object storage that is not on disk yet. `every_model` adds
    the models a run may name besides the challengers every run computes. `chosen` adds what a run would publish: the
    models of each series and the intervals from four rolling origins, so it costs five times the models."""
    dataset = manifest.get(name)
    panel = load_panel(dataset, data_dir, open_storage)
    history, actual = split(panel, dataset)

    subset = _intermittent(history)
    models: dict[str, ModelResult] = {}
    covered: list[Coverage] = []
    by_level: list[Coverage] = []
    levels: list[Level] = levels_of(panel.keys, dataset) if chosen else []

    def published(history: Matrix, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
        made, found, groups = forecast_chosen(
            history, actual, panel.price, dataset, CHALLENGERS, tuple(quantiles), levels
        )
        covered.extend(found)
        by_level.extend(groups)
        return made

    scored = {**(ALL_MODELS if every_model else MODELS), **(extra or {}), **({CHOSEN: published} if chosen else {})}
    for model_name, model in scored.items():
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
        rows = subset  # scored apart too, since an aggregate score can hide a miss on them (04 §6)
        if rows.any():  # none: no breakout, rather than scores of nothing that look like zeros
            scores |= {
                INTERMITTENT_PREFIX + metric: value
                for metric, value in metrics.score(
                    history[rows],
                    actual[rows],
                    forecast.point[rows],
                    forecast.quantiles[rows],
                    QUANTILES,
                    weight=panel.price[rows],
                    season_length=dataset.season_length,
                ).items()
            }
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
            intermittent_series=int(subset.sum()),
        ),
        quantiles=QUANTILES,
        models=models,
        chosen_coverage=tuple(covered),
        level_coverage=tuple(by_level),
    )
    path = data_dir / "results" / dataset.name / f"{commit[:12]}{'-dirty' if dirty else ''}.json"
    result.write(path)
    return result, path
