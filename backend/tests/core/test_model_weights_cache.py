"""The local cache of pretrained models' weights (horizon.core.model_weights): private to the process's user."""

import os
import sys
from pathlib import Path

import pytest

from horizon.core.model_weights import WeightsChanged, private

posix = pytest.mark.skipif(sys.platform == "win32", reason="a Windows user's temporary directory is private")


@posix
def test_the_cache_is_a_directory_of_this_user_s_inside_any_directory(tmp_path: Path) -> None:
    shared = tmp_path / "volume"
    shared.mkdir(mode=0o777)
    shared.chmod(0o777)  # like a mounted emptyDir: anyone may write it
    mine = private(shared)
    assert mine == shared / f"user-{os.getuid()}"
    assert mine.stat().st_mode & 0o777 == 0o700
    assert private(shared) == mine  # again: the same directory


@posix
def test_a_cache_others_may_write_is_refused(tmp_path: Path) -> None:
    mine = tmp_path / f"user-{os.getuid()}"
    mine.mkdir()
    mine.chmod(0o770)
    with pytest.raises(WeightsChanged):
        private(tmp_path)


@posix
def test_a_link_in_place_of_the_cache_is_refused(tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir(mode=0o700)
    (tmp_path / f"user-{os.getuid()}").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(WeightsChanged):
        private(tmp_path)
