"""Pretrained models (issue #100): a small Chronos-Bolt with random weights, built here, so no network and no
download. Its forecasts mean nothing; their shape, order and the checks on the weights do."""

from __future__ import annotations

import json
import os
import pickle
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("chronos")  # the foundation group; the dev group installs it

import torch  # noqa: E402

from horizon.core.model_weights import Weights, WeightsChanged, verify  # noqa: E402
from horizon.ml.foundation import CHRONOS_BOLT_SMALL, PRETRAINED  # noqa: E402
from horizon.ml.foundation.chronos import MAX_CONTEXT, Pretrained  # noqa: E402

QUANTILES = (0.1, 0.5, 0.9)


@pytest.fixture(scope="module")
def model(tmp_path_factory: pytest.TempPathFactory, small_chronos: Callable[[Path], Weights]) -> Pretrained:
    directory = tmp_path_factory.mktemp("chronos")
    return Pretrained(small_chronos(directory), directory)


def history() -> np.ndarray:
    rng = np.random.default_rng(3)
    values = rng.poisson(6, size=(5, 60)).astype(float)
    values[1, :50] = np.nan  # launched late
    values[2, 10:20] = np.nan  # missing periods
    values[3] = 0.0  # never sold
    values[4, :-1] = np.nan  # one known period
    return values


def test_every_series_gets_ordered_non_negative_quantiles_with_the_median_as_point(model: Pretrained) -> None:
    made = model(history(), horizon=13, season_length=52, quantiles=QUANTILES)
    assert made.point.shape == (5, 13) and made.quantiles.shape == (5, 13, 3)
    assert np.isfinite(made.quantiles).all() and (made.quantiles >= 0).all()
    assert (np.diff(made.quantiles, axis=2) >= 0).all()
    assert np.array_equal(made.point, made.quantiles[:, :, 1])


def test_quantiles_outside_the_model_s_levels_and_without_the_median(model: Pretrained) -> None:
    made = model(history(), horizon=4, season_length=52, quantiles=(0.05, 0.25, 0.95))
    assert made.quantiles.shape == (5, 4, 3) and (np.diff(made.quantiles, axis=2) >= 0).all()
    assert made.point.shape == (5, 4) and np.isfinite(made.point).all()


def test_only_the_last_periods_are_read(model: Pretrained) -> None:
    long = np.concatenate([np.full((5, 40), 1e6), history(), history(), history()], axis=1)
    assert long.shape[1] > MAX_CONTEXT
    recent = long[:, -MAX_CONTEXT:]
    first = model(long, horizon=3, season_length=52, quantiles=QUANTILES)
    second = model(recent, horizon=3, season_length=52, quantiles=QUANTILES)
    assert np.allclose(first.quantiles, second.quantiles)


def test_the_model_runs_on_the_cpu_without_cuda_and_can_be_pickled(model: Pretrained) -> None:
    again = pickle.loads(pickle.dumps(model))  # noqa: S301 - bytes this test made
    made = again(history(), horizon=2, season_length=52, quantiles=QUANTILES)
    assert made.point.shape == (5, 2)
    assert torch.cuda.is_available() or next(iter(_devices())) == "cpu"


def _devices() -> set[str]:
    from horizon.ml.foundation import chronos

    return {str(pipeline.model.device.type) for pipeline in chronos._loaded.values()}


def test_weights_load_only_with_their_pinned_checksums(
    tmp_path: Path, small_chronos: Callable[[Path], Weights]
) -> None:
    weights = small_chronos(tmp_path)
    verify(weights, tmp_path)
    data = tmp_path / "model.safetensors"
    data.write_bytes(data.read_bytes()[:-1] + b"\x00")  # one byte changed
    with pytest.raises(WeightsChanged):
        verify(weights, tmp_path)
    with pytest.raises(WeightsChanged):
        Pretrained(weights, tmp_path)(history(), horizon=2, season_length=52, quantiles=QUANTILES)
    (tmp_path / "config.json").unlink()
    with pytest.raises(WeightsChanged):
        verify(weights, tmp_path)


@pytest.mark.parametrize(
    ("name", "revision", "files"),
    [
        ("Chronos", "0" * 40, {"config.json": "0" * 64}),
        ("chronos", "main", {"config.json": "0" * 64}),
        ("chronos", "0" * 40, {"../config.json": "0" * 64}),
        ("chronos", "0" * 40, {"model.bin": "0" * 64}),  # pickle: never
        ("chronos", "0" * 40, {"config.json": "abc"}),
        ("chronos", "0" * 40, {}),
        ("raw", "0" * 40, {"config.json": "0" * 64}),  # a tenant data class: OCI grants match it anywhere
    ],
)
def test_a_version_is_pinned_by_safe_names_and_checksums(name: str, revision: str, files: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        Weights(name, "test", revision, files)


def test_torch_uses_the_cpus_the_process_may_use(tmp_path: Path) -> None:
    from horizon.ml.foundation.chronos import _cgroup_quota, available_cpus

    assert 1 <= available_cpus() <= (os.cpu_count() or 1)
    assert _cgroup_quota(tmp_path) is None  # no cgroup files
    (tmp_path / "cpu.max").write_text("max 100000\n", encoding="ascii")
    assert _cgroup_quota(tmp_path) is None
    (tmp_path / "cpu.max").write_text("150000 100000\n", encoding="ascii")  # a pod limited to 1.5 CPUs
    assert _cgroup_quota(tmp_path) == 1.5
    (tmp_path / "cpu.max").unlink()
    (tmp_path / "cpu").mkdir()
    (tmp_path / "cpu" / "cpu.cfs_period_us").write_text("100000", encoding="ascii")
    (tmp_path / "cpu" / "cpu.cfs_quota_us").write_text("-1", encoding="ascii")  # cgroup v1 without a quota
    assert _cgroup_quota(tmp_path) is None
    (tmp_path / "cpu" / "cpu.cfs_quota_us").write_text("200000", encoding="ascii")
    assert _cgroup_quota(tmp_path) == 2.0


def test_the_pinned_model_is_chronos_bolt_small() -> None:
    assert PRETRAINED == {"chronos_bolt_small": CHRONOS_BOLT_SMALL}
    assert set(CHRONOS_BOLT_SMALL.files) == {"config.json", "model.safetensors"}
    assert CHRONOS_BOLT_SMALL.prefix == f"models/chronos_bolt_small/{CHRONOS_BOLT_SMALL.revision}/"
    assert len(json.dumps(CHRONOS_BOLT_SMALL.sha256)) == 66
