"""Running the suite on the CI sample (synthetic-tiny) and storing the result."""

import json
import math
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from horizon.benchmarks.datasets import DEMAND_FILE, ITEMS_FILE, DatasetMismatch, dataset_sha256, load_panel
from horizon.benchmarks.manifest import Manifest, load_manifest
from horizon.benchmarks.results import Result
from horizon.benchmarks.runner import run

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / "benchmarks" / "datasets.toml"


@pytest.fixture(scope="module")
def manifest() -> Manifest:
    return load_manifest(MANIFEST)


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("benchmarks")


@pytest.fixture(scope="module")
def first(manifest: Manifest, data_dir: Path) -> tuple[Result, Path]:
    return run(manifest, "synthetic-tiny", data_dir)


def test_ci_sample_matches_its_pinned_checksum(first: tuple[Result, Path], manifest: Manifest) -> None:
    result, _ = first
    assert result.dataset == "synthetic-tiny"
    assert result.dataset_sha256 == manifest.get("synthetic-tiny").sha256


def test_split_is_the_frozen_one(first: tuple[Result, Path]) -> None:
    split = first[0].split
    assert (split.test_start, split.horizon, split.season_length) == ("2026-08-31", 13, 52)
    assert split.train_periods == 104 - 13
    assert split.series == 200


@pytest.mark.parametrize("model", ["seasonal_naive", "ets", "tsb"])
def test_every_model_scores_every_metric(first: tuple[Result, Path], model: str) -> None:
    scores = first[0].models[model]
    assert scores.seconds >= 0
    for name in ("wape", "bias", "mase", "pinball", "coverage_80"):
        value = scores.metrics[name]
        assert value is not None and math.isfinite(value), name
    assert 0 < (scores.metrics["wape"] or 0) < 2


def test_result_records_what_produced_it(first: tuple[Result, Path], manifest: Manifest) -> None:
    result = first[0]
    tiny = manifest.get("synthetic-tiny")
    assert result.entry_sha256 == tiny.entry_sha256()
    assert result.seed == 42
    assert result.commit and result.uv_lock_sha256 and len(result.uv_lock_sha256) == 64
    assert {"python", "platform", "cpus", "numpy", "polars"} <= set(result.host)


def test_result_is_stored_by_dataset_and_commit(first: tuple[Result, Path], data_dir: Path) -> None:
    result, path = first
    suffix = "-dirty" if result.dirty else ""
    assert path == data_dir / "results" / "synthetic-tiny" / f"{result.commit[:12]}{suffix}.json"
    assert Result.from_dict(json.loads(path.read_text(encoding="utf-8"))) == result


def test_same_input_and_seed_give_identical_metrics_from_scratch(
    manifest: Manifest, tmp_path: Path, first: tuple[Result, Path]
) -> None:
    again, _ = run(manifest, "synthetic-tiny", tmp_path)  # a fresh directory: the data is generated again
    assert {m: r.metrics for m, r in again.models.items()} == {m: r.metrics for m, r in first[0].models.items()}


def test_an_edited_cache_is_regenerated_not_scored(
    manifest: Manifest, tmp_path: Path, first: tuple[Result, Path]
) -> None:
    run(manifest, "synthetic-tiny", tmp_path)
    items = tmp_path / "datasets" / "synthetic-tiny" / ITEMS_FILE
    items.write_bytes(items.read_bytes().replace(b",", b";", 3))
    again, _ = run(manifest, "synthetic-tiny", tmp_path)
    assert {m: r.metrics for m, r in again.models.items()} == {m: r.metrics for m, r in first[0].models.items()}


def test_duplicate_rows_for_a_series_and_period_are_refused(manifest: Manifest, tmp_path: Path) -> None:
    run(manifest, "synthetic-tiny", tmp_path)
    directory = tmp_path / "datasets" / "synthetic-tiny"
    demand = directory / DEMAND_FILE
    lines = demand.read_bytes().splitlines(keepends=True)
    demand.write_bytes(b"".join([*lines, lines[1]]))
    pinned = replace(manifest.get("synthetic-tiny"), sha256=dataset_sha256(directory) or "")
    changed = replace(manifest, datasets={**manifest.datasets, "synthetic-tiny": pinned})
    with pytest.raises(ValueError, match="more than one row"):
        run(changed, "synthetic-tiny", tmp_path)


def test_data_that_does_not_match_the_manifest_stops_the_run(manifest: Manifest, data_dir: Path) -> None:
    wrong = replace(manifest.get("synthetic-tiny"), sha256="0" * 64)
    changed = replace(manifest, datasets={**manifest.datasets, "synthetic-tiny": wrong})
    with pytest.raises(DatasetMismatch, match="sha256"):
        run(changed, "synthetic-tiny", data_dir)


def test_split_beyond_the_data_is_refused(manifest: Manifest, data_dir: Path) -> None:
    late = replace(manifest.get("synthetic-tiny"), test_start=date(2026, 11, 16))
    changed = replace(manifest, datasets={**manifest.datasets, "synthetic-tiny": late})
    with pytest.raises(ValueError, match="past the last period"):
        run(changed, "synthetic-tiny", data_dir)


def test_object_storage_datasets_are_not_loadable_yet(manifest: Manifest, data_dir: Path) -> None:
    public = replace(
        manifest.get("synthetic-tiny"),
        name="public",
        source="object-storage",
        uri="s3://benchmarks/public.parquet",
        license="CC-BY-4.0",
    )
    changed = replace(manifest, datasets={"public": public})
    with pytest.raises(ValueError, match="object storage"):
        run(changed, "public", data_dir)


def test_a_period_with_no_row_in_any_series_stays_on_the_axis(manifest: Manifest, tmp_path: Path) -> None:
    run(manifest, "synthetic-tiny", tmp_path)
    directory = tmp_path / "datasets" / "synthetic-tiny"
    demand = directory / DEMAND_FILE
    lines = demand.read_bytes().splitlines(keepends=True)
    demand.write_bytes(b"".join([lines[0], *(line for line in lines[1:] if not line.startswith(b"2025-06-02"))]))
    pinned = replace(manifest.get("synthetic-tiny"), sha256=dataset_sha256(directory) or "")
    panel = load_panel(pinned, tmp_path)
    assert len(panel.periods) == 104
    column = panel.periods.index(date(2025, 6, 2))
    assert not panel.quantity[:, column].any()


def test_a_date_off_the_calendar_is_refused(manifest: Manifest, tmp_path: Path) -> None:
    run(manifest, "synthetic-tiny", tmp_path)
    directory = tmp_path / "datasets" / "synthetic-tiny"
    demand = directory / DEMAND_FILE
    demand.write_bytes(demand.read_bytes().replace(b"2025-06-02", b"2025-06-03", 1))
    pinned = replace(manifest.get("synthetic-tiny"), sha256=dataset_sha256(directory) or "")
    with pytest.raises(ValueError, match="not week starts"):
        load_panel(pinned, tmp_path)
