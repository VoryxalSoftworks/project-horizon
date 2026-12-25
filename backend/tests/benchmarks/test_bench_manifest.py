"""The datasets manifest: what each benchmark dataset is, where it lives and how it is split."""

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from horizon.benchmarks.manifest import ManifestError, load_manifest

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / "benchmarks" / "datasets.toml"

VALID = """
format_version = 1

[datasets.tiny]
description = "a tiny synthetic dataset"
source = "synthetic"
profile = "tiny"
seed = 42
bucket = "week"
season_length = 52
test_start = 2026-08-31
horizon = 13
sha256 = "{sha}"
"""
SHA = "a" * 64


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "benchmarks" / "datasets.toml"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_checked_in_manifest_lists_the_synthetic_suite() -> None:
    manifest = load_manifest(MANIFEST)
    assert {"synthetic-tiny", "synthetic-default"} <= set(manifest.datasets)
    tiny = manifest.get("synthetic-tiny")
    assert (tiny.source, tiny.profile, tiny.seed) == ("synthetic", "tiny", 42)
    assert tiny.test_start == date(2026, 8, 31) and tiny.horizon == 13 and tiny.season_length == 52


def test_checked_in_manifest_lists_the_public_subset() -> None:
    m5 = load_manifest(MANIFEST).get("m5-ca1-weekly")
    assert (m5.source, m5.bucket, m5.season_length, m5.horizon) == ("object-storage", "week", 52, 13)
    assert m5.uri == "s3://horizon-lake-local/benchmarks/public/m5-ca1-weekly/"
    assert m5.license is not None and "CC BY 4.0" in m5.license


def test_the_ten_store_subset_names_the_levels_of_its_items() -> None:
    manifest = load_manifest(MANIFEST)
    ten, one = manifest.get("m5-weekly"), manifest.get("m5-ca1-weekly")
    assert (ten.item_levels, ten.location_levels) == ({"department": 2, "category": 1}, {"state": 1})
    assert (ten.test_start, ten.horizon, ten.license) == (one.test_start, one.horizon, one.license)
    # An entry without levels keeps the hash that stored results were made with.
    assert one.item_levels is None and one.entry_sha256().startswith("4d076e7066117f0a")


@pytest.mark.parametrize("wrong", ["{ department = 0 }", '{ department = "2" }', "2"])
@pytest.mark.parametrize("key", ["item_levels", "location_levels"])
def test_levels_are_numbers_of_code_parts(tmp_path: Path, key: str, wrong: str) -> None:
    with pytest.raises(ManifestError, match=key):
        load_manifest(write(tmp_path, VALID.format(sha=SHA) + f"{key} = {wrong}\n"))


def test_valid_entry_loads(tmp_path: Path) -> None:
    manifest = load_manifest(write(tmp_path, VALID.format(sha=SHA)))
    assert manifest.get("tiny").sha256 == SHA
    assert manifest.root == tmp_path


def test_unknown_dataset_is_an_error(tmp_path: Path) -> None:
    manifest = load_manifest(write(tmp_path, VALID.format(sha=SHA)))
    with pytest.raises(ManifestError, match="unknown dataset 'nope'"):
        manifest.get("nope")


def test_unknown_field_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="unknown field"):
        load_manifest(write(tmp_path, VALID.format(sha=SHA) + 'colour = "blue"\n'))


@pytest.mark.parametrize("name", ['"../outside"', '"Tiny"', '"a/b"'])
def test_dataset_names_are_safe_directory_names(tmp_path: Path, name: str) -> None:
    text = VALID.format(sha=SHA).replace("[datasets.tiny]", f"[datasets.{name}]")
    with pytest.raises(ManifestError, match="lowercase letters"):
        load_manifest(write(tmp_path, text))


def test_checksum_must_be_a_sha256(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="sha256"):
        load_manifest(write(tmp_path, VALID.format(sha="abc")))


def test_split_must_be_positive(tmp_path: Path) -> None:
    text = VALID.format(sha=SHA).replace("horizon = 13", "horizon = 0")
    with pytest.raises(ManifestError, match="horizon"):
        load_manifest(write(tmp_path, text))


def test_synthetic_entry_names_a_known_profile(tmp_path: Path) -> None:
    text = VALID.format(sha=SHA).replace('profile = "tiny"', 'profile = "huge"')
    with pytest.raises(ManifestError, match="profile"):
        load_manifest(write(tmp_path, text))


def test_object_storage_entry_needs_an_s3_uri_and_a_licence(tmp_path: Path) -> None:
    entry = """
[datasets.public]
description = "a public dataset"
source = "object-storage"
uri = "https://example.com/data.parquet"
season_length = 52
test_start = 2016-03-28
horizon = 4
sha256 = "{sha}"
"""
    with pytest.raises(ManifestError, match="s3://") as error:
        load_manifest(write(tmp_path, "format_version = 1\n" + entry.format(sha=SHA)))
    assert "license" in str(error.value)


PUBLIC = """
format_version = 1

[datasets.public]
description = "a public dataset"
source = "object-storage"
uri = "s3://horizon-lake-local/benchmarks/public/public/"
license = "CC BY 4.0"
bucket = "week"
season_length = 52
test_start = 2016-03-28
horizon = 4
sha256 = "{sha}"
"""


def test_object_storage_entry_loads(tmp_path: Path) -> None:
    public = load_manifest(write(tmp_path, PUBLIC.format(sha=SHA))).get("public")
    assert (public.source, public.bucket, public.license) == ("object-storage", "week", "CC BY 4.0")
    assert public.uri == "s3://horizon-lake-local/benchmarks/public/public/"


def test_object_storage_entry_needs_a_period(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="missing field 'bucket'"):
        load_manifest(write(tmp_path, PUBLIC.format(sha=SHA).replace('bucket = "week"\n', "")))


def test_object_storage_uri_names_a_prefix(tmp_path: Path) -> None:
    text = PUBLIC.format(sha=SHA).replace("public/public/", "public/data.csv")
    with pytest.raises(ManifestError, match="prefix"):
        load_manifest(write(tmp_path, text))


def test_object_storage_entry_names_its_licence(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="license"):
        load_manifest(write(tmp_path, PUBLIC.format(sha=SHA).replace('"CC BY 4.0"', '" "')))


def test_format_version_is_checked(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="format_version"):
        load_manifest(write(tmp_path, VALID.format(sha=SHA).replace("format_version = 1", "format_version = 2")))


def test_entry_hash_changes_when_the_split_changes(tmp_path: Path) -> None:
    tiny = load_manifest(write(tmp_path, VALID.format(sha=SHA))).get("tiny")
    assert tiny.entry_sha256() == replace(tiny).entry_sha256()
    assert tiny.entry_sha256() != replace(tiny, horizon=12).entry_sha256()
