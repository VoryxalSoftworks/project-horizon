"""Temporary directories of a process that was killed are removed; those in use are not."""

import os
import time
from pathlib import Path

import pytest

from horizon.modules.ingestion.infrastructure.scratch import MAX_AGE_SECONDS, scratch


def test_what_a_killed_process_left_is_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    before = tmp_path / f"horizon-ingest-{os.getpid()}-0123456789ab-x"  # this container's program, before a restart
    other = tmp_path / "horizon-ingest-0-0123456789ab-x"  # another worker that runs
    dead = tmp_path / "horizon-ingest-0-ba9876543210-x"
    foreign = tmp_path / "something-else"
    for directory in (before, other, dead, foreign):
        directory.mkdir()
        (directory / "rows").write_bytes(b"x")
    long_ago = time.time() - MAX_AGE_SECONDS - 60
    os.utime(dead, (long_ago, long_ago))

    with scratch() as first, scratch() as second:
        assert first != second and first.is_dir() and second.is_dir()
        assert (before.exists(), dead.exists()) == (False, False)
    assert sorted(tmp_path.iterdir()) == sorted([other, foreign])
