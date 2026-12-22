"""The processors this process may use, and turns on them for work that runs on several threads.

A model that computes on more threads than there are processors is slower, not faster: OpenMP's threads spin while
they wait for one another. `available_cpus` says how many there are, a pod's CPU limit included. `reserved` lends them,
so that two trainings of the global model at once take turns instead of competing. Work that does not reserve, such as
the pretrained model and the statistical ones, is not counted.

A thread cannot be cancelled: the training of an activity attempt that timed out runs to its end, and the next attempt
in the same process waits for it, inside its own time limit."""

from __future__ import annotations

import math
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_change = threading.Condition()
_lent = 0  # processors lent to work in progress, guarded by _change


def available_cpus() -> int:
    """The CPUs this process may use: its cgroup's quota where it has one (a pod's limit; cgroup v2, else v1),
    else its affinity."""
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    quota = cgroup_quota()
    return cpus if quota is None else max(1, min(cpus, math.ceil(quota)))


def cgroup_quota(root: Path = Path("/sys/fs/cgroup")) -> float | None:
    """CPUs of the cgroup's quota, or None without one."""
    try:
        limit, period = (root / "cpu.max").read_text(encoding="ascii").split()
        return None if limit == "max" else int(limit) / int(period)
    except (OSError, ValueError):
        pass
    try:
        limit = (root / "cpu" / "cpu.cfs_quota_us").read_text(encoding="ascii").strip()
        period = (root / "cpu" / "cpu.cfs_period_us").read_text(encoding="ascii").strip()
        return None if int(limit) <= 0 else int(limit) / int(period)  # -1: no quota
    except (OSError, ValueError):
        return None


@contextmanager
def reserved(most: int) -> Iterator[int]:
    """How many threads the work inside may use: `most`, or every processor when there are fewer. Work that does not
    fit in the processors left waits here, in its thread, until other work ends. Never reserve inside a reservation:
    it would wait for itself."""
    global _lent  # noqa: PLW0603 - the processors are the process's, and so is their count
    cpus = available_cpus()
    threads = min(most, cpus)
    with _change:
        _change.wait_for(lambda: _lent + threads <= cpus)
        _lent += threads
    try:
        yield threads
    finally:
        with _change:
            _lent -= threads
            _change.notify_all()
