"""Temporary directories of the ingest activities. They hold a tenant's rows, several gigabytes for a large extract.

A directory is removed when its activity ends. A process that is killed cannot do that, and in a pod its files outlive
it. So each new directory first removes what such a process left: the directories of an earlier process with this
one's number (a container's program always has the same), and any older than an attempt can be."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

MAX_AGE_SECONDS = 3600.0  # beyond the longest attempt (`workflows.uploads.BATCH_TIMEOUT`)
_PREFIX = "horizon-ingest-"
_RUN = uuid.uuid4().hex[:12]  # of this process


@contextmanager
def scratch() -> Iterator[Path]:
    """An empty directory, removed with what is in it at the end."""
    _remove_leftovers()
    prefix = f"{_PREFIX}{os.getpid()}-{_RUN}-"
    with tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True) as directory:
        yield Path(directory)


def _remove_leftovers() -> None:
    for directory in Path(tempfile.gettempdir()).glob(f"{_PREFIX}*"):
        pid, run, _ = directory.name.removeprefix(_PREFIX).split("-", 2)
        try:
            old = time.time() - directory.stat().st_mtime > MAX_AGE_SECONDS
        except FileNotFoundError:  # its activity ended meanwhile
            continue
        if run != _RUN and (old or pid == str(os.getpid())):
            shutil.rmtree(directory, ignore_errors=True)
