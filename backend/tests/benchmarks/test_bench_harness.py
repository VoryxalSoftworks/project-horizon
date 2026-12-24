"""Running the suite on the CI sample (synthetic-tiny) and storing the result."""

import hashlib
import json
import math
from dataclasses import replace
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from horizon.benchmarks import datasets, runner
from horizon.benchmarks.datasets import DEMAND_FILE, ITEMS_FILE, DatasetMismatch, dataset_sha256, load_panel
from horizon.benchmarks.manifest import Manifest, load_manifest
from horizon.benchmarks.results import Result
from horizon.benchmarks.runner import run
from horizon.core.platform.object_storage import ObjectAccessDenied, ObjectNotFound

# Each test generates or scores a dataset.
pytestmark = pytest.mark.slow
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


@pytest.mark.parametrize(
    "model",
    ["seasonal_naive", "ets", "tsb", "croston", "sba", "adida", "theta", "naive", "drift", "mean", "window_mean"],
)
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


class FakeStorage:
    """The calls the loader makes on `ObjectStorage`, over a dict of objects. A key in `denied` may not be read."""

    def __init__(
        self, objects: dict[str, bytes], bucket: str = "horizon-lake-local", denied: frozenset[str] = frozenset()
    ) -> None:
        self.objects = objects
        self.denied = denied
        self.bucket = bucket
        self.reads: list[str] = []
        self.closed = False

    async def download(self, key: str, path: Path) -> str:
        self.reads.append(key)
        if key in self.denied:
            raise ObjectAccessDenied(f"access denied to an object in bucket {self.bucket}")
        if key not in self.objects:
            raise ObjectNotFound(f"no such object in bucket {self.bucket}")
        path.write_bytes(self.objects[key])
        return hashlib.sha256(self.objects[key]).hexdigest()

    def close(self) -> None:
        self.closed = True


PREFIX = "benchmarks/public/public/"


@pytest.fixture(scope="module")
def public(manifest: Manifest, first: tuple[Result, Path], data_dir: Path) -> tuple[Manifest, dict[str, bytes]]:
    """synthetic-tiny's files, served as an object-storage dataset."""
    directory = data_dir / "datasets" / "synthetic-tiny"
    objects = {PREFIX + name: (directory / name).read_bytes() for name in (DEMAND_FILE, ITEMS_FILE)}
    entry = replace(
        manifest.get("synthetic-tiny"),
        name="public",
        source="object-storage",
        profile=None,
        seed=None,
        uri=f"s3://horizon-lake-local/{PREFIX}",
        license="CC BY 4.0",
    )
    return replace(manifest, datasets={"public": entry}), objects


def test_an_object_storage_dataset_is_downloaded_then_checked(
    public: tuple[Manifest, dict[str, bytes]], first: tuple[Result, Path], tmp_path: Path
) -> None:
    changed, objects = public
    storage = FakeStorage(objects)
    result, _ = run(changed, "public", tmp_path, open_storage=lambda: storage)
    assert sorted(storage.reads) == sorted(objects) and storage.closed
    # The same bytes as the synthetic run, so the same scores.
    assert {name: model.metrics for name, model in result.models.items()} == {
        name: model.metrics for name, model in first[0].models.items()
    }
    assert (tmp_path / "datasets" / "public" / DEMAND_FILE).read_bytes() == objects[PREFIX + DEMAND_FILE]


def test_a_matching_local_copy_is_not_downloaded_again(
    public: tuple[Manifest, dict[str, bytes]], tmp_path: Path
) -> None:
    changed, objects = public
    run(changed, "public", tmp_path, open_storage=lambda: FakeStorage(objects))
    again = FakeStorage(objects)
    run(changed, "public", tmp_path, open_storage=lambda: again)
    assert again.reads == []


def test_object_storage_data_that_does_not_match_stops_the_run(
    public: tuple[Manifest, dict[str, bytes]], tmp_path: Path
) -> None:
    changed, objects = public
    edited = {**objects, PREFIX + DEMAND_FILE: objects[PREFIX + DEMAND_FILE].replace(b",", b";", 1)}
    with pytest.raises(DatasetMismatch, match="sha256"):
        run(changed, "public", tmp_path, open_storage=lambda: FakeStorage(edited))


def test_the_prefix_is_read_from_the_configured_bucket(
    public: tuple[Manifest, dict[str, bytes]], tmp_path: Path
) -> None:
    changed, objects = public
    storage = FakeStorage(objects, bucket="horizon-lake-sandbox")
    run(changed, "public", tmp_path, open_storage=lambda: storage)
    assert sorted(storage.reads) == sorted(objects) and storage.closed


def test_mismatching_data_is_not_kept(public: tuple[Manifest, dict[str, bytes]], tmp_path: Path) -> None:
    changed, objects = public
    edited = {**objects, PREFIX + ITEMS_FILE: objects[PREFIX + ITEMS_FILE] + b"\n"}
    with pytest.raises(DatasetMismatch):
        run(changed, "public", tmp_path, open_storage=lambda: FakeStorage(edited))
    assert not [path for path in (tmp_path / "datasets" / "public").rglob("*") if path.is_file()]


def test_a_failed_download_leaves_the_verified_copy_in_place(
    public: tuple[Manifest, dict[str, bytes]], tmp_path: Path
) -> None:
    changed, objects = public
    run(changed, "public", tmp_path, open_storage=lambda: FakeStorage(objects))
    directory = tmp_path / "datasets" / "public"
    before = {name: (directory / name).read_bytes() for name in (DEMAND_FILE, ITEMS_FILE)}
    repinned = replace(changed.get("public"), sha256="0" * 64)
    with pytest.raises(DatasetMismatch):
        run(
            replace(changed, datasets={"public": repinned}),
            "public",
            tmp_path,
            open_storage=lambda: FakeStorage(objects),
        )
    assert {name: (directory / name).read_bytes() for name in before} == before
    # Nothing of the failed download is left beside it.
    assert [path.name for path in (tmp_path / "datasets").iterdir()] == ["public"]


def test_a_download_does_not_read_the_files_back(
    public: tuple[Manifest, dict[str, bytes]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    changed, objects = public
    hashed: list[str] = []
    original = datasets.sha256_file
    monkeypatch.setattr(datasets, "sha256_file", lambda path: hashed.append(path.name) or original(path))
    run(changed, "public", tmp_path, open_storage=lambda: FakeStorage(objects))
    assert hashed == []  # an empty directory has nothing to hash, and the download hashes what it received


def test_a_local_copy_with_one_file_is_downloaded_again(
    public: tuple[Manifest, dict[str, bytes]], tmp_path: Path
) -> None:
    changed, objects = public
    run(changed, "public", tmp_path, open_storage=lambda: FakeStorage(objects))
    (tmp_path / "datasets" / "public" / ITEMS_FILE).unlink()
    again = FakeStorage(objects)
    run(changed, "public", tmp_path, open_storage=lambda: again)
    assert sorted(again.reads) == sorted(objects)


def test_a_missing_file_names_the_dataset_and_the_file(
    public: tuple[Manifest, dict[str, bytes]], tmp_path: Path
) -> None:
    changed, objects = public
    partial = {key: value for key, value in objects.items() if not key.endswith(ITEMS_FILE)}
    with pytest.raises(ValueError, match=f"public: no {ITEMS_FILE}"):
        run(changed, "public", tmp_path, open_storage=lambda: FakeStorage(partial))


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


def test_a_file_the_identity_may_not_read_is_one_line(
    public: tuple[Manifest, dict[str, bytes]], tmp_path: Path
) -> None:
    changed, objects = public
    denied = FakeStorage(objects, denied=frozenset({PREFIX + DEMAND_FILE}))
    with pytest.raises(
        ValueError, match=f"public: cannot read {DEMAND_FILE} under {PREFIX} in bucket .*: access denied"
    ):
        run(changed, "public", tmp_path, open_storage=lambda: denied)
    assert denied.closed
    assert not [path for path in (tmp_path / "datasets").rglob("*") if path.is_file()]


def test_the_intermittent_series_are_scored_apart(first: tuple[Result, Path]) -> None:
    result, _ = first
    assert result.split.intermittent_series is not None
    assert 0 < result.split.intermittent_series < result.split.series
    for model in result.models.values():
        assert {f"intermittent_{metric}" for metric in ("wape", "bias", "mase", "pinball")} <= set(model.metrics)
        assert model.metrics["intermittent_wape"] != model.metrics["wape"]


def test_a_launch_is_not_counted_as_periods_without_demand() -> None:
    # Smooth once it sells: the weeks before its first sale do not make it intermittent.
    late = np.concatenate([np.zeros(60), np.full(40, 5.0) + np.tile([0.0, 1.0], 20)])
    sparse = np.tile([0.0, 0.0, 6.0, 0.0], 25)
    assert runner._intermittent(np.vstack([late, sparse])).tolist() == [False, True]


def test_a_dataset_without_intermittent_series_has_no_breakout(
    manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "_intermittent", lambda history: np.zeros(len(history), dtype=bool))
    result, _ = run(manifest, "synthetic-tiny", tmp_path)
    assert result.split.intermittent_series == 0
    assert not [metric for model in result.models.values() for metric in model.metrics if "intermittent" in metric]


def test_arima_is_scored_on_request(manifest: Manifest, tmp_path: Path) -> None:
    result, _ = run(manifest, "synthetic-tiny", tmp_path, every_model=True)
    assert "arima" in result.models and result.models["arima"].metrics["wape"] is not None
