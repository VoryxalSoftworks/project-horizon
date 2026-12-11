"""The `worker` runtime role: registers the workflows of its task queue and shuts down gracefully."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import pytest

from horizon.core.workflows.sample import SampleWorkflow, greet
from horizon.entrypoints.worker import DEFAULT_TASK_QUEUE, REGISTRY, main, serve


def test_the_default_task_queue_runs_the_sample() -> None:
    registration = REGISTRY[DEFAULT_TASK_QUEUE]

    assert SampleWorkflow in registration.workflows
    assert greet in registration.activities


@dataclass
class _FakeWorker:
    events: list[str] = field(default_factory=list)
    _stopped: asyncio.Event = field(default_factory=asyncio.Event)

    async def run(self) -> None:
        self.events.append("running")
        await self._stopped.wait()
        self.events.append("drained")  # Temporal's run() returns once running activities finish

    async def shutdown(self) -> None:
        self.events.append("shutdown requested")
        self._stopped.set()


def test_a_stop_signal_drains_running_work_then_returns() -> None:
    async def scenario() -> list[str]:
        worker, stop = _FakeWorker(), asyncio.Event()
        serving = asyncio.create_task(serve(worker, stop))
        await asyncio.sleep(0)
        stop.set()
        await asyncio.wait_for(serving, timeout=2)
        return worker.events

    assert asyncio.run(scenario()) == ["running", "shutdown requested", "drained"]


def test_a_worker_that_fails_stops_the_process() -> None:
    class _Broken:
        async def run(self) -> None:
            raise RuntimeError("lost the server")

        async def shutdown(self) -> None:
            raise AssertionError("not reached")

    with pytest.raises(RuntimeError, match="lost the server"):
        asyncio.run(serve(_Broken(), asyncio.Event()))


def test_the_worker_refuses_to_start_without_temporal_settings(
    deployed: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([]) != 0
    assert "HORIZON_TEMPORAL_ADDRESS" in capsys.readouterr().err


def test_an_unknown_task_queue_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--task-queue", "nope"])
