"""Chronos-Bolt as a model of the zoo (`horizon.ml.backtest.Model`).

- **Context:** the last `MAX_CONTEXT` periods of each series. An unknown period, before the launch or missing,
  is NaN, which the model masks. Its cost grows with the context: 156 weeks (three seasons) is about 50 s per
  10,000 series and forecast on one core.
- **Quantiles:** the model's own, at the run's levels; between its levels (0.1 to 0.9) they are interpolated,
  and a level outside them takes the nearest one. The point is the median. Clipped at zero; never decreasing.
- **Device:** a GPU when torch sees one, the CPU otherwise. Torch uses as many threads as the process has CPUs:
  its CPU quota (cgroup) when it has one, not the host's cores, so a pod limited to 2 CPUs runs 2. A runner that
  runs parts on several threads at once divides them (`threads`).
- **Weights:** loaded once per process and directory, after `horizon.core.model_weights.verify`, from
  safetensors only, with no network and no code from the model's files.
"""

from __future__ import annotations

import math
import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch
from chronos import BaseChronosPipeline

from horizon.core.model_weights import Weights, verify
from horizon.ml.baselines import Forecast
from horizon.ml.metrics import Matrix

MAX_CONTEXT = 156
BATCH = 256  # series per call: memory stays small, and larger batches are not faster on a CPU
_MEDIAN = 0.5
_LOWEST, _HIGHEST = 0.1, 0.9  # the model's own levels

_loaded: dict[tuple[str, str], BaseChronosPipeline] = {}
_loading = threading.Lock()


@dataclass(frozen=True, slots=True)
class Pretrained:
    """A pretrained model whose verified weights are in `directory`. It keeps no state, so it can be pickled
    to another process, which loads the weights again."""

    weights: Weights
    directory: Path
    threads: int | None = None  # torch's threads; None: the CPUs this process may use

    def __call__(self, history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
        if horizon < 1:
            raise ValueError(f"horizon must be positive, got {horizon}")
        pipeline = _pipeline(self.weights, self.directory, self.threads or available_cpus())
        nearest = [min(max(q, _LOWEST), _HIGHEST) for q in quantiles]  # the model warns, per batch, otherwise
        levels = sorted({*nearest, _MEDIAN})
        context = np.asarray(history[:, -MAX_CONTEXT:], dtype=np.float32)
        count = len(context)
        made = np.zeros((count, horizon, len(levels)))
        known = np.isfinite(context).any(axis=1)  # a series with nothing known gets zero
        rows = np.flatnonzero(known)
        for start in range(0, rows.size, BATCH):
            part = rows[start : start + BATCH]
            with torch.inference_mode():
                found, _ = pipeline.predict_quantiles(
                    torch.from_numpy(context[part]), prediction_length=horizon, quantile_levels=levels
                )
            made[part] = found.to(torch.float64).cpu().numpy()
        made = np.maximum.accumulate(np.maximum(np.nan_to_num(made, nan=0.0), 0.0), axis=2)
        point = made[:, :, levels.index(_MEDIAN)]
        bands = made[:, :, [levels.index(q) for q in nearest]]
        return Forecast(point=point, quantiles=bands)


def available_cpus() -> int:
    """The CPUs this process may use: its cgroup's quota where it has one (a pod's limit; cgroup v2, else v1),
    else its affinity."""
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    quota = _cgroup_quota()
    return cpus if quota is None else max(1, min(cpus, math.ceil(quota)))


def _cgroup_quota(root: Path = Path("/sys/fs/cgroup")) -> float | None:
    """CPUs of the cgroup's quota, or None without one."""
    try:
        limit, period = (root / "cpu.max").read_text(encoding="ascii").split()
        return None if limit == "max" else int(limit) / int(period)
    except (OSError, ValueError):
        pass
    try:
        limit = (root / "cpu" / "cpu.cfs_quota_us").read_text(encoding="ascii").strip()
        period = (root / "cpu" / "cpu.cfs_period_us").read_text(encoding="ascii").strip()
        return None if int(limit) <= 0 else int(limit) / int(period)  # -1: no quota
    except (OSError, ValueError):
        return None


def _pipeline(weights: Weights, directory: Path, threads: int) -> BaseChronosPipeline:
    key = (str(directory), weights.sha256)
    with _loading:
        torch.set_num_threads(threads)
        if key not in _loaded:
            verify(weights, directory)
            _loaded[key] = BaseChronosPipeline.from_pretrained(
                directory,
                device_map="cuda" if torch.cuda.is_available() else "cpu",
                dtype=torch.float32,
                local_files_only=True,
                use_safetensors=True,
                trust_remote_code=False,
            )
        return _loaded[key]
