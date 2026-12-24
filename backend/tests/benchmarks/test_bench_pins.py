"""Every synthetic dataset of the checked-in manifest matches its pin (issue #261).

A synthetic dataset is regenerated from its profile, seed and bucket, so a generator change can move its SHA-256
without anyone noticing until `make bench` stops. This regenerates each one (about 12 s, most of it
`synthetic-default`) and names every dataset whose pin moved, with the hash it has now. CI runs it on Linux.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from horizon.benchmarks.datasets import dataset_sha256
from horizon.benchmarks.manifest import Manifest, load_manifest
from horizon.synthetic import resolve, write_dataset

# Each test generates or scores a dataset.
pytestmark = pytest.mark.slow
MANIFEST = Path(__file__).resolve().parents[3] / "benchmarks" / "datasets.toml"


def moved_pins(manifest: Manifest, out: Path) -> dict[str, str]:
    """The synthetic datasets whose regenerated data does not match the pin, with the SHA-256 it has."""
    moved = {}
    for name, dataset in sorted(manifest.datasets.items()):
        if dataset.source != "synthetic":
            continue
        assert dataset.profile is not None and dataset.bucket is not None
        directory = out / name
        write_dataset(resolve(dataset.profile, seed=dataset.seed, bucket=dataset.bucket), directory)
        actual = dataset_sha256(directory)
        if actual != dataset.sha256:
            moved[name] = str(actual)
    return moved


def test_every_synthetic_dataset_matches_its_pin(tmp_path: Path) -> None:
    moved = moved_pins(load_manifest(MANIFEST), tmp_path)

    assert moved == {}, f"a generator change moved these pins; if intended, set them in {MANIFEST.name}: {moved}"


def test_a_moved_pin_is_reported_with_its_new_hash(tmp_path: Path) -> None:
    checked_in = load_manifest(MANIFEST)
    tiny = checked_in.get("synthetic-tiny")
    wrong = Manifest(checked_in.path, {tiny.name: replace(tiny, sha256="0" * 64)})

    assert moved_pins(wrong, tmp_path) == {tiny.name: tiny.sha256}
