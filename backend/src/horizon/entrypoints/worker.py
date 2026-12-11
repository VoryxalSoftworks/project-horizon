"""Entrypoint of the `worker` runtime role: runs the Temporal workflows and activities of one task queue.

`python -m horizon.entrypoints.worker [--task-queue NAME]`. SIGTERM or SIGINT stops polling for new work
and gives running activities `HORIZON_WORKER_SHUTDOWN_SECONDS` to finish, so a rollout never cuts one off;
Temporal retries any that don't. The process refuses to start without Temporal settings.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

from temporalio.worker import Worker

from horizon.core.logging import configure_logging
from horizon.core.settings import Settings, SettingsError, load_settings
from horizon.core.temporal import connect
from horizon.core.workflows.sample import SampleWorkflow, greet

logger = logging.getLogger("horizon.worker")

DEFAULT_TASK_QUEUE = "horizon-default"


@dataclass(frozen=True)
class Registration:
    workflows: Sequence[type]
    activities: Sequence[Callable[..., Any]]


# Task queue → what its workers run. Modules add their workflows here as they gain them.
REGISTRY: dict[str, Registration] = {
    DEFAULT_TASK_QUEUE: Registration(workflows=[SampleWorkflow], activities=[greet]),
}


class _Runnable(Protocol):
    async def run(self) -> None: ...
    async def shutdown(self) -> None: ...


async def serve(worker: _Runnable, stop: asyncio.Event) -> None:
    """Run until `stop` is set, then shut down gracefully. A worker that fails ends the process."""
    running = asyncio.create_task(worker.run())
    stopping = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait({running, stopping}, return_when=asyncio.FIRST_COMPLETED)
    if running in done:
        stopping.cancel()
        running.result()  # raises the worker's error
        return
    logger.info("stopping: no new work, finishing running activities")
    await worker.shutdown()
    await running
    logger.info("stopped")


def _stop_on_signals(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows event loops
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))


async def run_worker(settings: Settings, task_queue: str) -> None:
    registration = REGISTRY[task_queue]
    client = await connect(settings)
    worker = Worker(
        client,
        task_queue=task_queue,
        workflows=registration.workflows,
        activities=registration.activities,
        graceful_shutdown_timeout=timedelta(seconds=settings.worker_shutdown_seconds),
    )
    stop = asyncio.Event()
    _stop_on_signals(stop)
    logger.info("worker started", extra={"task_queue": task_queue, "namespace": settings.temporal_namespace})
    await serve(worker, stop)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="horizon.entrypoints.worker")
    parser.add_argument("--task-queue", default=DEFAULT_TASK_QUEUE, choices=sorted(REGISTRY))
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
        if not settings.temporal_configured:
            raise SettingsError("invalid configuration: the worker needs Temporal; set HORIZON_TEMPORAL_ADDRESS")
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return 2
    configure_logging(level=settings.log_level, environment=settings.environment)
    asyncio.run(run_worker(settings, args.task_queue))
    return 0


if __name__ == "__main__":
    sys.exit(main())
