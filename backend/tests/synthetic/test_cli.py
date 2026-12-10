from pathlib import Path

import pytest

from horizon.synthetic import owned_files
from horizon.synthetic.__main__ import main


def test_cli_writes_the_canonical_and_erp_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--profile", "tiny", "--out", str(tmp_path)]) == 0
    assert all((tmp_path / name).is_file() for name in owned_files())
    assert "200 series" in capsys.readouterr().out


def test_refuses_non_empty_output_without_overwrite(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    keep = tmp_path / "notes.txt"
    keep.write_text("not generated", encoding="utf-8")
    assert main(["--profile", "tiny", "--out", str(tmp_path)]) == 2
    assert "not empty" in capsys.readouterr().err
    assert main(["--profile", "tiny", "--out", str(tmp_path), "--overwrite"]) == 0
    assert keep.read_text(encoding="utf-8") == "not generated"


def test_rejects_out_of_bounds_settings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--series", "999999", "--out", str(tmp_path)]) == 2
    assert "series must be between" in capsys.readouterr().err
    assert not any(tmp_path.iterdir())
