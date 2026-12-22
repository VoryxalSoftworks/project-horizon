"""The processors a process may use, and work that takes turns on them (issues #100 and #365)."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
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
    entered, leave = threading.Semaphore(0), threading.Semaphore(0)

    def work() -> None:
        with cpus.reserved(4):
            entered.release()
            leave.acquire(timeout=30)

    workers = [_started(work) for _ in range(together + 1)]
    for _ in range(together):
        assert entered.acquire(timeout=10)
    assert not entered.acquire(timeout=0.3)  # the last one waits while the others are inside
    leave.release()
    assert entered.acquire(timeout=10)  # and enters when one leaves
    leave.release(together)
    _finished(workers)


def test_a_failure_gives_the_processors_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cpus, "available_cpus", lambda: 1)
    with pytest.raises(RuntimeError), cpus.reserved(4):
        raise RuntimeError

    def work() -> None:
        with cpus.reserved(4):
            pass

    _finished([_started(work)])


def _started(work: Callable[[], None]) -> threading.Thread:
    thread = threading.Thread(target=work, daemon=True)  # daemon: one that waits for ever fails, and hangs nothing
    thread.start()
    return thread


def _finished(threads: list[threading.Thread]) -> None:
    for thread in threads:
        thread.join(timeout=10)
    assert not any(thread.is_alive() for thread in threads)
