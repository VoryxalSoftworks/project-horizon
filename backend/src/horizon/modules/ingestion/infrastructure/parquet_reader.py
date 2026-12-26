"""Read a tenant's Parquet file without trusting it: in a process of its own, with limits (`parquet_process`).

What the first and last bytes tell is checked here, before any library reads the file. The process gets the path of the
file and no environment, so it has no credential of the worker. It is ended when it takes too long, and on Linux it may
use `MEMORY` more than it starts with. Problems with the file come back as a `Rejection`; anything else is raised, so
that Temporal tries again.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess  # noqa: S404  # this program's own module, with fixed arguments
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from horizon.core.lake import PART_ROWS, ROW_GROUP_ROWS
from horizon.modules.ingestion.domain.mapping import ColumnMapping
from horizon.modules.ingestion.domain.uploads import Rejection

MEMORY = 1024 * 1024 * 1024
INSPECT_SECONDS = 60.0
STAGE_SECONDS = 600.0
MAX_FOOTER_BYTES = 16 * 1024 * 1024
_PROCESS = "horizon.modules.ingestion.infrastructure.parquet_process"
_MAGIC, _ENCRYPTED = b"PAR1", b"PARE"
_TAIL = 8  # the footer's length and the magic bytes


class ParquetRefused(Exception):  # noqa: N818 - the verdict on a file, not a failure
    def __init__(self, rejection: Rejection) -> None:
        super().__init__(rejection.value)
        self.rejection = rejection


class ReaderFailed(Exception):  # noqa: N818 - of this platform, not of the file: worth another attempt
    """The reading process failed for a reason that is not the file's."""


@dataclass(frozen=True, slots=True)
class StagedParts:
    parts: tuple[tuple[Path, int], ...]  # each file and its rows, in the file's order; none when there are problems
    problems: tuple[dict[str, object], ...]


async def inspect_parquet(path: Path) -> tuple[str, ...]:
    """The file's column names, trimmed and checked. Raises `ParquetRefused`."""
    answer = await _read(path, {"task": "inspect"}, INSPECT_SECONDS)
    return tuple(answer["header"])


async def stage_parquet(path: Path, mapping: ColumnMapping, directory: Path) -> StagedParts:
    """Conform the file to the mapping's dataset, as Parquet parts in `directory`. Raises `ParquetRefused`."""
    request = {
        "task": "stage",
        "mapping": mapping.as_dict(),
        "directory": str(directory),
        "part_rows": PART_ROWS,
        "row_group_rows": ROW_GROUP_ROWS,
    }
    answer = await _read(path, request, STAGE_SECONDS)
    parts = tuple((directory / Path(part["name"]).name, int(part["rows"])) for part in answer["parts"])
    return StagedParts(parts, tuple(answer["problems"]))


async def _read(path: Path, request: dict[str, Any], seconds: float) -> dict[str, Any]:
    await asyncio.to_thread(_check_ends, path)
    body = json.dumps(request | {"path": str(path), "memory": MEMORY}).encode()
    started: list[subprocess.Popen[bytes]] = []
    stop = threading.Event()
    try:
        return await asyncio.to_thread(_run, body, seconds, started, stop)
    except asyncio.CancelledError:  # the thread cannot be cancelled; the process it waits for can be ended
        stop.set()
        for process in started:
            process.kill()
        raise


def _check_ends(path: Path) -> None:
    size = path.stat().st_size
    with path.open("rb") as file:
        head = file.read(len(_MAGIC))
        if size < len(_MAGIC) + _TAIL:
            raise ParquetRefused(Rejection.UNREADABLE)
        file.seek(size - _TAIL)
        tail = file.read(_TAIL)
    if _ENCRYPTED in (head, tail[4:]):
        raise ParquetRefused(Rejection.ENCRYPTED)
    footer = int.from_bytes(tail[:4], "little")
    if head != _MAGIC or tail[4:] != _MAGIC or footer > size - len(_MAGIC) - _TAIL:
        raise ParquetRefused(Rejection.UNREADABLE)
    if footer > MAX_FOOTER_BYTES:
        raise ParquetRefused(Rejection.LIMITS_EXCEEDED)


def _run(body: bytes, seconds: float, started: list[subprocess.Popen[bytes]], stop: threading.Event) -> dict[str, Any]:
    process = subprocess.Popen(  # noqa: S603 - this program's own module
        [sys.executable, "-I", "-m", _PROCESS],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_environment(),
    )
    started.append(process)
    if stop.is_set():  # cancelled while it started
        process.kill()
    try:
        output, errors = process.communicate(body, timeout=seconds)
    except subprocess.TimeoutExpired:
        raise ParquetRefused(Rejection.LIMITS_EXCEEDED) from None
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    if process.returncode == 0:
        answer: dict[str, Any] = json.loads(output)
        if "rejection" in answer:
            raise ParquetRefused(Rejection(answer["rejection"]))
        return answer
    if _crashed(process.returncode):
        out_of_memory = b"bad_alloc" in errors
        raise ParquetRefused(Rejection.LIMITS_EXCEEDED if out_of_memory else Rejection.UNREADABLE)
    # The last line names the error. It is this program's: errors about the file are answers.
    reason = errors.decode("utf-8", "replace").strip().rsplit("\n", 1)[-1].split(":", 1)[0]
    raise ReaderFailed(f"the reading process ended with {process.returncode}: {reason[:100]}")


def _crashed(code: int) -> bool:
    """Whether the library crashed on the file. An end from outside (SIGKILL, SIGTERM) says nothing about the file."""
    if sys.platform == "win32":
        return code >= 0xC0000000 or code == 3  # an exception code, or abort()
    return -code in (signal.SIGABRT, signal.SIGSEGV, signal.SIGBUS, signal.SIGFPE, signal.SIGILL)


def _environment() -> dict[str, str]:
    """Nothing of the worker's. The plain allocator asks for what it needs, which the memory limit counts."""
    kept = {name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ}
    return kept | {"ARROW_DEFAULT_MEMORY_POOL": "system", "MALLOC_ARENA_MAX": "1", "OMP_NUM_THREADS": "1"}
