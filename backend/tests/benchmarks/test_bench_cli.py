"""The one command: `python -m horizon.benchmarks run|compare|list`."""

from pathlib import Path

import pytest

from horizon.benchmarks.__main__ import main

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = str(ROOT / "benchmarks" / "datasets.toml")


def test_list_shows_the_datasets(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", "--manifest", MANIFEST]) == 0
    out = capsys.readouterr().out
    assert "synthetic-tiny" in out and "synthetic-default" in out


@pytest.mark.slow
def test_run_then_compare(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["run", "synthetic-tiny", "--manifest", MANIFEST, "--data-dir", str(tmp_path)]
    assert main(args) == 0
    stored = sorted((tmp_path / "results" / "synthetic-tiny").glob("*.json"))
    assert len(stored) == 1
    out = capsys.readouterr().out
    assert "seasonal_naive" in out and "wape" in out and str(stored[0]) in out
    assert "intermittent or lumpy" in out.splitlines()[0]
    assert sum(line.startswith("    intermittent and lumpy: wape") for line in out.splitlines()) == 12  # each model

    assert main(["compare", str(stored[0]), str(stored[0])]) == 0
    out = capsys.readouterr().out
    assert "wape" in out and "regress" not in out


def test_unknown_dataset_exits_with_an_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "nope", "--manifest", MANIFEST, "--data-dir", str(tmp_path)]) == 2
    assert "unknown dataset" in capsys.readouterr().err
