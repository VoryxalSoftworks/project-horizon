import json
from pathlib import Path

import pytest

from horizon.synthetic import owned_files
from horizon.synthetic.__main__ import main


def test_cli_writes_the_canonical_and_erp_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--profile", "tiny", "--out", str(tmp_path)]) == 0
    assert all((tmp_path / name).is_file() for name in owned_files())
    assert "200 series" in capsys.readouterr().out


def test_refuses_non_empty_output_without_overwrite(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--profile", "tiny", "--out", str(tmp_path)]) == 0
    keep = tmp_path / "notes.txt"
    keep.write_text("not generated", encoding="utf-8")
    assert main(["--profile", "tiny", "--out", str(tmp_path)]) == 2
    assert "not empty" in capsys.readouterr().err
    assert main(["--profile", "tiny", "--out", str(tmp_path), "--overwrite"]) == 0
    assert keep.read_text(encoding="utf-8") == "not generated"


def test_overwrite_refuses_a_directory_the_generator_did_not_create(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = tmp_path / "canonical" / "items.csv"  # same name as a generated file
    mine.parent.mkdir()
    mine.write_text("my own items", encoding="utf-8")
    assert main(["--profile", "tiny", "--out", str(tmp_path), "--overwrite"]) == 2
    assert "was not created by the generator" in capsys.readouterr().err
    assert mine.read_text(encoding="utf-8") == "my own items"


def test_refuses_to_write_through_a_symbolic_link(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    try:
        (out / "canonical").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("creating symbolic links is not allowed here (Windows without developer mode)")
    assert main(["--profile", "tiny", "--out", str(out), "--overwrite"]) == 2
    assert "symbolic link" in capsys.readouterr().err
    assert not any(elsewhere.iterdir())


def test_rejects_out_of_bounds_settings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--series", "999999", "--out", str(tmp_path)]) == 2
    assert "series must be between" in capsys.readouterr().err
    assert not any(tmp_path.iterdir())


def test_until_ends_the_history_the_week_before(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--profile", "sample", "--until", "2026-12-28", "--out", str(tmp_path)]) == 0
    assert "500 series x 156 weeks" in capsys.readouterr().out
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert (manifest["last_period"], manifest["profile"]["until"]) == ("2026-12-21", "2026-12-28")
