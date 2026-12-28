"""Reading the time of each test file from the logs of `ci` (issue #503)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from integration_times import middle, seconds_by_file  # noqa: E402

LOG = """\
integration (1)\tpytest\t2026-12-26T16:48:13.8131063Z 39.08s call     tests/migrations/test_one.py::test_a[True]
integration (1)\tpytest\t2026-12-26T16:48:13.8132805Z 2.95s setup    tests/migrations/test_one.py::test_a[True]
integration (2)\tpytest\t2026-12-26T16:48:13.8133000Z 61.50s teardown tests/integration/test_two.py::test_b
integration (2)\tpytest\t2026-12-26T16:48:13.8134000Z 19.90s call     tests/integration/test_fast.py::test_c
integration (2)\tpytest\t2026-12-26T16:48:13.8135000Z = 12 passed in 99.00s =
"""


def test_the_times_of_a_file_add_up_and_fast_files_are_left_out() -> None:
    assert seconds_by_file(LOG.splitlines()) == {"test_two.py": 62, "test_one.py": 42}


def test_a_slow_runner_does_not_decide_the_table() -> None:
    runs = [{"test_a.py": 198, "test_b.py": 160}, {"test_a.py": 342, "test_b.py": 170}, {"test_a.py": 257, "test_new.py": 30}]
    assert list(middle(runs).items()) == [("test_a.py", 257), ("test_b.py", 165), ("test_new.py", 30)]
