from pathlib import Path

import pytest

from horizon.synthetic import output, owned_files, resolve, write_dataset


def _bytes(out: Path) -> dict[str, bytes]:
    return {name: (out / name).read_bytes() for name in owned_files()}


def test_same_seed_gives_identical_files(tmp_path: Path) -> None:
    write_dataset(resolve("tiny"), tmp_path / "a")
    write_dataset(resolve("tiny"), tmp_path / "b")
    assert _bytes(tmp_path / "a") == _bytes(tmp_path / "b")


def test_different_seed_changes_output(tmp_path: Path) -> None:
    first = write_dataset(resolve("tiny", seed=1), tmp_path / "a")
    second = write_dataset(resolve("tiny", seed=2), tmp_path / "b")
    assert first["files"] != second["files"]


def test_chunk_size_does_not_change_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(output, "ROW_GROUP_ROWS", 5_000)  # force several row groups across chunk borders
    write_dataset(resolve("tiny", series=1_000, years=1, chunk_size=256), tmp_path / "small")
    write_dataset(resolve("tiny", series=1_000, years=1, chunk_size=4_096), tmp_path / "large")
    assert _bytes(tmp_path / "small") == _bytes(tmp_path / "large")


def test_monthly_bucket_is_deterministic(tmp_path: Path) -> None:
    first = write_dataset(resolve("tiny", bucket="month"), tmp_path / "a")
    second = write_dataset(resolve("tiny", bucket="month"), tmp_path / "b")
    assert first == second
    assert first["periods"] == 24
