"""The test files are collected in any order (issue #527). Which files run together depends on what a branch changes
(`tools/check.py --changed`); that no two directories share a name is in `tools/tests/test_check_changed.py`."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.slow
def test_the_files_of_two_directories_are_collected_together() -> None:
    """In this order, `from conftest import ...` in the first file found the `conftest` of the second."""
    files = ["tests/migrations/test_grant_runs_purge.py", "tests/synthetic/test_profiles.py"]
    collected = subprocess.run(  # noqa: S603 - argv is the test interpreter and the files above
        [sys.executable, "-m", "pytest", "-q", "--collect-only", "-m", "", *files],
        cwd=Path(__file__).parents[1],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert collected.returncode == 0, collected.stdout[-2000:]
    assert all(f"{file}::" in collected.stdout for file in files)
