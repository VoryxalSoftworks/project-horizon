"""The processors a process may use, and work that takes turns on them (issues #100 and #365)."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from horizon.ml import cpus


def test_the_quota_of_the_process_counts(tmp_path: Path) -> None:
    assert 1 <= cpus.available_cpus() <= (os.cpu_count() or 1)
    assert cpus.cgroup_quota(tmp_path) is None  # no cgroup files
    (tmp_path / "cpu.max").write_text("max 100000\n", encoding="ascii")
    assert cpus.cgroup_quota(tmp_path) is None
    (tmp_path / "cpu.max").write_text("150000 100000\n", encoding="ascii")  # a pod limited to 1.5 CPUs
    assert cpus.cgroup_quota(tmp_path) == 1.5
    (tmp_path / "cpu.max").unlink()
    (tmp_path / "cpu").mkdir()
    (tmp_path / "cpu" / "cpu.cfs_period_us").write_text("100000", encoding="ascii")
    (tmp_path / "cpu" / "cpu.cfs_quota_us").write_text("-1", encoding="ascii")  # cgroup v1 without a quota
    assert cpus.cgroup_quota(tmp_path) is None
    (tmp_path / "cpu" / "cpu.cfs_quota_us").write_text("200000", encoding="ascii")
    assert cpus.cgroup_quota(tmp_path) == 2.0


@pytest.mark.parametrize(("available", "threads"), [(1, 1), (2, 2), (4, 4), (12, 4)])
def test_work_gets_no_more_threads_than_processors(
    monkeypatch: pytest.MonkeyPatch, available: int, threads: int
) -> None:
    monkeypatch.setattr(cpus, "available_cpus", lambda: available)
    with cpus.reserved(4) as given:
        assert given == threads


@pytest.mark.parametrize(("available", "together"), [(1, 1), (2, 1), (4, 1), (6, 1), (8, 2)])
def test_work_that_does_not_fit_waits_for_its_turn(
    monkeypatch: pytest.MonkeyPatch, available: int, together: int
) -> None:
    monkeypatch.setattr(cpus, "available_cpus", lambda: available)
    inside, most, lock = 0, 0, threading.Lock()
    full = threading.Barrier(together)  # breaks unless as many as fit are inside at once

    def work(_: int) -> None:
        nonlocal inside, most
        with cpus.reserved(4):
            with lock:
                inside += 1
                most = max(most, inside)
            full.wait(timeout=10)
            with lock:
                inside -= 1

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(work, range(4)))
    assert most == together


def test_a_failure_gives_the_processors_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cpus, "available_cpus", lambda: 1)
    with pytest.raises(RuntimeError), cpus.reserved(4):
        raise RuntimeError
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(_threads).result(timeout=10) == 1


def _threads() -> int:
    with cpus.reserved(4) as given:
        return given
