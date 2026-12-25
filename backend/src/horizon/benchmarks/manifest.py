"""The datasets manifest (`benchmarks/datasets.toml`): what each dataset is, where it lives, how it is split.

Data is never in git. A synthetic dataset is regenerated from its profile and seed; any other dataset
lives in object storage, as the same canonical files under one prefix. Each entry pins a SHA-256 of its
data and a frozen split (testing-strategy §5), so a result always names exactly what it measured.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime
from pathlib import Path
from typing import Literal, cast

from horizon.synthetic import PROFILES

FORMAT_VERSION = 1
Source = Literal["synthetic", "object-storage"]
_REQUIRED = ("description", "source", "season_length", "test_start", "horizon", "sha256")
_BY_SOURCE: dict[str, tuple[str, ...]] = {
    "synthetic": ("profile", "seed", "bucket"),
    "object-storage": ("uri", "license", "bucket"),
}
_SHA256 = re.compile(r"[0-9a-f]{64}")
# Names become directory names under the data directory: no separators, no dots.
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


class ManifestError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Dataset:
    name: str
    description: str
    source: Source
    season_length: int  # periods in a season (52 for weekly data with a yearly cycle)
    test_start: date  # first period of the test window; training is every period before it
    horizon: int  # periods in the test window
    sha256: str  # of the files the harness reads (runner.dataset_sha256 for synthetic data)
    profile: str | None = None
    seed: int | None = None
    bucket: str | None = None  # the period of the data: week or month
    uri: str | None = None
    license: str | None = None
    # Groups of items, and of locations, that the codes name, by how many of a code's parts (split at "_") they share.
    item_levels: dict[str, int] | None = None
    location_levels: dict[str, int] | None = None

    def entry_sha256(self) -> str:
        """Hash of the whole entry, so a result also records the split it used."""
        entry = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in asdict(self).items()}
        for levels in ("item_levels", "location_levels"):
            if entry[levels] is None:  # the hash of an entry without them is that of before they existed
                del entry[levels]
        return hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Manifest:
    path: Path
    datasets: dict[str, Dataset]

    @property
    def root(self) -> Path:
        """The repository the manifest belongs to (it lives in `<root>/benchmarks/`)."""
        return self.path.resolve().parent.parent

    def get(self, name: str) -> Dataset:
        if name not in self.datasets:
            raise ManifestError(f"unknown dataset {name!r}; the manifest has {', '.join(sorted(self.datasets))}")
        return self.datasets[name]


def _dataset(name: str, entry: dict[str, object]) -> Dataset:
    errors: list[str] = []
    if not _NAME.fullmatch(name):
        raise ManifestError(f"dataset name {name!r} must be lowercase letters, digits and hyphens")
    source = entry.get("source")
    if source not in _BY_SOURCE:
        raise ManifestError(f"{name}: source must be one of {', '.join(_BY_SOURCE)}, got {source!r}")
    expected = {*_REQUIRED, *_BY_SOURCE[str(source)]}
    errors += [f"unknown field {key!r}" for key in sorted(set(entry) - expected - {"item_levels", "location_levels"})]
    errors += [f"missing field {key!r}" for key in sorted(expected - set(entry))]

    for key in ("season_length", "horizon"):
        value = entry.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            errors.append(f"{key} must be a positive integer, got {value!r}")
    test_start = entry.get("test_start")
    if not isinstance(test_start, date) or isinstance(test_start, datetime):
        errors.append(f"test_start must be a date (YYYY-MM-DD), got {test_start!r}")
    sha256 = entry.get("sha256")
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        errors.append(f"sha256 must be 64 lowercase hex characters, got {sha256!r}")
    if source == "synthetic":
        profile = entry.get("profile")
        if profile not in PROFILES:
            errors.append(f"profile must be one of {', '.join(PROFILES)}, got {profile!r}")
        seed = entry.get("seed")
        if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
            errors.append(f"seed must be zero or positive, got {seed!r}")
    else:
        uri = entry.get("uri")
        if not isinstance(uri, str) or not uri.startswith("s3://"):
            errors.append(f"uri must be an object-storage URI (s3://bucket/prefix/), got {uri!r}")
        elif not uri.endswith("/") or uri.count("/") < 4:
            errors.append(f"uri must name the prefix that holds the dataset's files (s3://bucket/prefix/), got {uri!r}")
        licence = entry.get("license")
        if not isinstance(licence, str) or not licence.strip():
            errors.append("license must name the dataset's licence")
    if "bucket" in expected and entry.get("bucket") not in ("week", "month"):
        errors.append(f"bucket must be week or month, got {entry.get('bucket')!r}")
    for key in ("item_levels", "location_levels"):
        levels = entry.get(key, {"": 1})
        if not isinstance(levels, dict) or not all(type(parts) is int and parts > 0 for parts in levels.values()):
            errors.append(f"{key} must give each level a number of code parts, got {levels!r}")
    if errors:
        raise ManifestError(f"{name}: " + "; ".join(errors))

    values = {f.name: entry.get(f.name) for f in fields(Dataset) if f.name != "name"}
    return Dataset(name=name, **values)  # type: ignore[arg-type]  # types checked above


def load_manifest(path: Path) -> Manifest:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ManifestError(f"cannot read {path}: {error}") from error
    if raw.get("format_version") != FORMAT_VERSION:
        raise ManifestError(f"{path}: format_version must be {FORMAT_VERSION}, got {raw.get('format_version')!r}")
    unknown = set(raw) - {"format_version", "datasets"}
    if unknown:
        raise ManifestError(f"{path}: unknown top-level field(s) {', '.join(sorted(unknown))}")
    entries = cast(dict[str, dict[str, object]], raw.get("datasets", {}))
    return Manifest(path=path, datasets={name: _dataset(name, entry) for name, entry in entries.items()})
