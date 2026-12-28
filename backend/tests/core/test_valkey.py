"""The command batcher (horizon.core.valkey) against a stand-in client, to control when Valkey answers.

Tests about how long something takes run on a simulated clock (`simulate`): time passes while the batcher waits,
never while this machine runs code, so a slow or busy machine gets the same figures as a fast one.
"""

from __future__ import annotations

import asyncio
import selectors
import time
from collections.abc import Coroutine
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import NoScriptError, ResponseError

from horizon.core import cache, valkey
from horizon.core.http import rate_limits
from horizon.core.settings import load_settings
from horizon.core.valkey import MAX_COMMANDS, CommandBatcher, Script, ValkeyUnavailable
from horizon.entrypoints.api import create_app

SCRIPT = Script("return 1")
BUDGET = 0.05
REQUEST: ContextVar[str] = ContextVar("request", default="none")


class SimulatedClock(selectors.DefaultSelector):
    """Where the event loop sleeps until its next timer. This one moves the time there instead."""

    now = 0.0

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        ready = super().select(0)
        if not ready:
            assert timeout is not None, "every task waits for something that never comes"
            self.now += timeout
        return ready


class SimulatedLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self._simulated = SimulatedClock()
        super().__init__(self._simulated)
        self._clock_resolution = 1e-9  # the system's, 16 ms on Windows, would end short waits early

    def time(self) -> float:
        return self._simulated.now


def simulate[T](scenario: Coroutine[Any, Any, T]) -> T:
    """`asyncio.run` on a simulated clock, which the batcher reads too."""
    loop = SimulatedLoop()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(valkey, "time", SimpleNamespace(perf_counter=loop.time, monotonic=loop.time))
        return asyncio.run(scenario, loop_factory=lambda: loop)


async def timed[T](work: Coroutine[Any, Any, T]) -> tuple[T, float]:
    """The result of `work` and the seconds it took, on the clock of the loop that runs it."""
    clock = asyncio.get_running_loop().time
    started = clock()
    return await work, clock() - started


class FakePipeline:
    def __init__(self, client: FakeClient) -> None:
        self._client = client
        self._commands: list[tuple[Any, ...]] = []

    async def __aenter__(self) -> FakePipeline:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def execute_command(self, *args: Any) -> None:
        self._commands.append(args)

    async def execute(self, *, raise_on_error: bool) -> list[Any]:
        assert raise_on_error is False
        client = self._client
        client.pipelines.append(self._commands)
        client.contexts.add(REQUEST.get())
        client.in_flight += 1
        client.most_in_flight = max(client.most_in_flight, client.in_flight)
        try:
            await asyncio.sleep(client.delay + client.delay_per_command * len(self._commands))
        finally:
            client.in_flight -= 1
        client.finished += 1
        return [client.answer(args) for args in self._commands]


class FakeClient:
    """Answers each pipeline after `delay` seconds."""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.delay_per_command = 0.0
        self.contexts: set[str] = set()
        self.pipelines: list[list[tuple[Any, ...]]] = []
        self.in_flight = self.most_in_flight = self.finished = 0
        self.known_scripts = True
        self.down = False

    def pipeline(self, *, transaction: bool) -> FakePipeline:
        assert transaction is False
        return FakePipeline(self)

    def answer(self, args: tuple[Any, ...]) -> Any:
        if args[0] == "EVALSHA" and not self.known_scripts:
            return NoScriptError("no script")
        return ResponseError("wrong") if args[0] == "BAD" else args

    async def script_load(self, source: str) -> None:
        if self.down:
            raise ConnectionRefusedError
        await asyncio.sleep(self.delay)
        self.known_scripts = True


def batcher(client: FakeClient, **options: Any) -> CommandBatcher:
    return CommandBatcher(client, scripts=(SCRIPT,), **{"timeout": BUDGET, "max_wait": 1.0, **options})  # type: ignore[arg-type]


async def outcomes(commands: CommandBatcher, count: int) -> list[Any]:
    return await asyncio.gather(*(commands.run("GET", n) for n in range(count)), return_exceptions=True)


async def outcomes_of(client: FakeClient, count: int, **options: Any) -> list[Any]:
    return await outcomes(batcher(client, **options), count)


def test_a_burst_goes_in_capped_pipelines_one_at_a_time() -> None:
    client = FakeClient()
    replies = asyncio.run(outcomes_of(client, 2 * MAX_COMMANDS + 1))
    assert replies == [("GET", n) for n in range(2 * MAX_COMMANDS + 1)]  # each request its own reply
    assert [len(pipeline) for pipeline in client.pipelines] == [MAX_COMMANDS, MAX_COMMANDS, 1]
    assert client.most_in_flight == 1


def test_a_burst_against_a_silent_valkey_waits_three_budgets_at_most() -> None:
    client = FakeClient(delay=30)
    replies, elapsed = simulate(timed(outcomes_of(client, 2000)))
    assert all(isinstance(reply, ValkeyUnavailable) for reply in replies)
    assert len(client.pipelines) == 3  # then the breaker opens and the rest is not sent
    assert {reply.reason for reply in replies[3 * MAX_COMMANDS :]} == {"breaker_open"}
    assert elapsed <= 3 * (BUDGET + BUDGET / valkey._TICKS)  # a budget ends within one tick of its time


def test_one_pipeline_probes_after_the_breaker() -> None:
    async def scenario() -> tuple[int, list[Any], list[Any]]:
        client = FakeClient(delay=30)
        commands = batcher(client, trip_after=1, open_for=0.2)
        await outcomes(commands, 1)
        refused = await outcomes(commands, 5)
        sent = len(client.pipelines)
        await asyncio.sleep(0.25)
        client.delay = 0  # Valkey is back
        return sent, refused, await outcomes(commands, 5)

    sent, refused, served = simulate(scenario())
    assert sent == 1 and all(isinstance(reply, ValkeyUnavailable) for reply in refused)
    assert served == [("GET", n) for n in range(5)]


def test_a_busy_event_loop_does_not_use_up_the_budget() -> None:
    async def scenario() -> Any:
        commands = batcher(FakeClient(delay=BUDGET / 5))

        async def busy() -> None:
            for _ in range(5):
                time.sleep(2 * BUDGET)  # noqa: ASYNC251 - blocks the loop on purpose
                await asyncio.sleep(0)

        reply, _ = await asyncio.gather(commands.run("GET", 1), busy())
        return reply

    assert asyncio.run(scenario()) == ("GET", 1)


def test_a_busy_event_loop_cannot_keep_a_silent_valkey_waiting_forever() -> None:
    async def scenario() -> int:
        commands = batcher(FakeClient(delay=30))
        waiting = asyncio.create_task(outcomes(commands, 1))
        turns = 0
        while not waiting.done():
            time.sleep(BUDGET)  # noqa: ASYNC251 - every wait ends late
            await asyncio.sleep(0)
            turns += 1
            assert turns < 200
        return turns

    asyncio.run(scenario())


def test_a_pipeline_given_up_on_is_not_cancelled() -> None:
    async def scenario() -> tuple[Any, int]:
        client = FakeClient(delay=20 * BUDGET)
        (reply,) = await outcomes(batcher(client), 1)
        await asyncio.sleep(22 * BUDGET)
        return reply, client.finished

    reply, finished = simulate(scenario())
    assert isinstance(reply, ValkeyUnavailable) and finished == 1


def test_a_command_waits_for_its_turn_a_bounded_time() -> None:
    client = FakeClient(delay=BUDGET / 2)
    replies = simulate(outcomes_of(client, 20 * MAX_COMMANDS, max_wait=BUDGET))
    assert replies[0] == ("GET", 0)
    assert isinstance(replies[-1], ValkeyUnavailable) and replies[-1].reason == "queue_timeout"


def test_a_request_that_left_is_not_sent_and_the_others_are_served() -> None:
    async def scenario() -> tuple[Any, list[list[tuple[Any, ...]]]]:
        client = FakeClient()
        commands = batcher(client)
        gone, stays = (asyncio.create_task(commands.run("GET", name)) for name in ("gone", "stays"))
        await asyncio.sleep(0)
        gone.cancel()
        return await stays, client.pipelines

    reply, pipelines = asyncio.run(scenario())
    assert reply == ("GET", "stays") and len(pipelines) == 1


def test_only_the_commands_without_a_script_are_resent() -> None:
    async def scenario() -> tuple[list[Any], FakeClient]:
        client = FakeClient()
        client.known_scripts = False
        commands = batcher(client)
        return await asyncio.gather(commands.run("INCR", "a"), commands.evalsha(SCRIPT, ["k"], [1])), client

    (plain, scripted), client = asyncio.run(scenario())
    assert plain == ("INCR", "a") and scripted == ("EVALSHA", SCRIPT.sha, 1, "k", 1)
    assert client.pipelines[1] == [("EVALSHA", SCRIPT.sha, 1, "k", 1)]  # INCR ran once


def test_an_error_reply_fails_its_own_request_only() -> None:
    async def scenario() -> list[Any]:
        commands = batcher(FakeClient())
        return await asyncio.gather(commands.run("BAD"), commands.run("GET", 1), return_exceptions=True)

    bad, good = asyncio.run(scenario())
    assert isinstance(bad, ValkeyUnavailable) and bad.reason == "ResponseError"
    assert good == ("GET", 1)


def test_no_request_is_left_waiting_when_the_sender_is_stopped() -> None:
    async def scenario() -> list[Any]:
        commands = batcher(FakeClient(delay=30))
        waiting = asyncio.create_task(outcomes(commands, MAX_COMMANDS + 1))
        await asyncio.sleep(0.01)
        assert commands._sender is not None
        commands._sender.cancel()
        return await asyncio.wait_for(waiting, 1)

    assert {reply.reason for reply in simulate(scenario())} == {"sender_stopped"}


def test_a_script_is_named_as_valkey_names_it() -> None:
    assert Script("return 1").sha == "e0e1f9fabfc9d4800c877a703b823ac0578ff8db"


def test_after_a_warm_up_the_first_command_takes_one_pipeline() -> None:
    async def scenario() -> FakeClient:
        client = FakeClient()
        client.known_scripts = False
        commands = batcher(client)
        await commands.warm_up()
        await commands.evalsha(SCRIPT, ["k"], [])
        return client

    assert len(simulate(scenario()).pipelines) == 1


def test_a_warm_up_without_valkey_lets_the_process_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(valkey, "WARM_UP", 0.05)
    refused, silent = FakeClient(), FakeClient(delay=30)
    refused.down = True
    for client in (refused, silent):
        _, elapsed = simulate(timed(batcher(client).warm_up()))
        assert elapsed <= valkey.WARM_UP


@pytest.mark.integration
def test_the_api_warms_the_cache_the_limits_and_the_live_rows_before_it_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    warmed: list[CommandBatcher] = []

    async def noted(self: CommandBatcher) -> None:
        warmed.append(self)

    monkeypatch.setattr(CommandBatcher, "warm_up", noted)
    app = create_app(load_settings())
    with TestClient(app):
        # The tenant cache, the rate limits, and the live hub (#109): who is here, over a client of its own.
        assert len(warmed) == 3
        assert app.state.live._commands in warmed


def test_slow_commands_get_smaller_pipelines_until_they_fit() -> None:
    """Large values: 100 commands take four budgets, 10 take under half of one."""

    async def scenario() -> tuple[list[Any], list[int], int]:
        client = FakeClient()
        commands = batcher(client, open_for=0.01)
        client.delay_per_command = 4 * BUDGET / MAX_COMMANDS
        for _ in range(4):
            await outcomes(commands, MAX_COMMANDS)
            await asyncio.sleep(0.05)
        served = await outcomes(commands, 10)
        client.delay_per_command = 0.0
        client.pipelines.clear()
        for _ in range(10):
            await outcomes(commands, MAX_COMMANDS)
        return served, [len(pipeline) for pipeline in client.pipelines], commands._cap

    served, sizes, cap = simulate(scenario())
    assert served == [("GET", n) for n in range(10)]
    assert sizes[0] < MAX_COMMANDS and cap == MAX_COMMANDS  # and it grows back


def test_the_sender_carries_no_requests_context() -> None:
    client = FakeClient()

    async def scenario() -> None:
        commands = batcher(client)

        async def request(name: str) -> None:
            REQUEST.set(name)
            await commands.run("GET", name)

        await asyncio.gather(request("a"), request("b"))

    asyncio.run(scenario())
    assert client.contexts == {"none"}


@pytest.mark.parametrize("limit", [cache.WAIT_LIMIT, rate_limits.WAIT_LIMIT])
def test_a_slow_valkey_delays_a_request_less_than_a_second(limit: float) -> None:
    timeout = 0.1

    async def scenario() -> list[tuple[list[Any], float]]:
        commands = batcher(FakeClient(delay=0.03), timeout=timeout, max_wait=limit)
        return await asyncio.gather(*(timed(outcomes(commands, 1)) for _ in range(60 * MAX_COMMANDS)))  # 2 s of work

    assert limit <= 0.75
    answers = simulate(scenario())
    assert answers[0][0] == [("GET", 0)]
    assert {reply.reason for (reply,), _ in answers if isinstance(reply, ValkeyUnavailable)} == {"queue_timeout"}
    assert max(elapsed for _, elapsed in answers) <= limit + timeout < 1  # its turn, then one pipeline's budget
