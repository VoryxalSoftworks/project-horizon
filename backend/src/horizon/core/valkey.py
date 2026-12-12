"""Commands of many requests sent to Valkey together, within a budget (the cache and the rate limits use it).

- **Batching.** One sender per `CommandBatcher`: it sends what is queued as one pipeline, and what arrives
  meanwhile goes in the next one. A burst costs one connection, not one per request.
- **Capped pipelines.** A pipeline holds at most `MAX_COMMANDS`. Valkey's time grows with the pipeline, so one
  budget for a whole burst failed exactly under load; now a burst is answered from its front, and each pipeline
  has a budget of its own. The cap halves after a failed pipeline and grows back as they succeed: 100 values of
  250 KB never fit the budget, and would keep the breaker open for every tenant.
- **The budget is Valkey's time, not this process's.** It is counted in short waits, and one
  that the event loop was too busy to end on time counts as if it had ended on time. Replies that arrived
  while other requests used the CPU are read, not given up on.
- **Bounded queue.** A command waits for its turn at most `max_wait` of Valkey's time, so a Valkey that is slow
  but answers within the budget cannot delay every request without end.
- **Breaker.** After `trip_after` failed pipelines in a row nothing is sent for `open_for` seconds: what is
  queued fails at once. Then one pipeline probes Valkey.
- **Never cancelled.** A pipeline given up on ends in the background, within the client's socket timeout:
  redis-py drops a connection cancelled mid-command, and a slow Valkey would get a storm of reconnections.
- **Warm start.** Opening a connection costs several round trips, which a busy machine cannot fit in the budget:
  a process that calls `warm_up` before it serves does not lose its first burst.
- **Scripts** run by `EVALSHA`. A restarted or failed-over Valkey forgot them: they are loaded again and only
  the commands that got NOSCRIPT are resent (NOSCRIPT ran nothing, so nothing runs twice).

Any failure is `ValkeyUnavailable`, for the caller to go on without Valkey.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import time
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import NoScriptError, RedisError

MAX_COMMANDS = 100  # per pipeline; measured: with every core busy, 200 still missed the 50 ms budget at times
MIN_COMMANDS = 5  # per pipeline, however many fail
GROWTH = 5  # commands the cap grows by after each pipeline that succeeds
TRIP_AFTER = 3  # failed pipelines in a row that open the breaker
OPEN_FOR = 1.0  # seconds nothing is sent once the breaker is open
WARM_UP = 1.0  # seconds `warm_up` takes at most
_TICKS = 5  # waits a budget is made of

logger = logging.getLogger("horizon.valkey")


class ValkeyUnavailable(Exception):
    """Valkey did not answer a command; `reason` is the error's type name or `breaker_open`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Script:
    """A Lua script, named by its SHA-1 as Valkey does."""

    source: str

    @property
    def sha(self) -> str:
        return hashlib.sha1(self.source.encode(), usedforsecurity=False).hexdigest()


@dataclass(eq=False, slots=True)
class _Command:
    args: tuple[Any, ...]
    reply: asyncio.Future[Any]
    queued_at: float  # on the batcher's clock of Valkey time


class CommandBatcher:
    """Sends commands to Valkey for one use (cache, rate limits), with that use's budget.

    `timeout`: seconds Valkey has to answer a pipeline. `max_wait`: seconds of Valkey's time a command may wait
    in the queue, so a Valkey slower than the load cannot build an endless one.
    """

    def __init__(
        self,
        client: Redis,
        *,
        scripts: Sequence[Script],
        timeout: float,
        max_wait: float,
        trip_after: int = TRIP_AFTER,
        open_for: float = OPEN_FOR,
    ) -> None:
        self._client = client
        self._scripts = {script: script.sha for script in scripts}
        self._timeout = timeout
        self._max_wait = max_wait
        self._trip_after = trip_after
        self._open_for = open_for
        self._queue: deque[_Command] = deque()
        self._batch: list[_Command] = []  # in flight
        self._sender: asyncio.Task[None] | None = None
        self._cap = MAX_COMMANDS  # commands the next pipeline may hold
        self._clock = 0.0  # Valkey time used so far
        self._failures = 0  # failed pipelines in a row
        self._open_until = 0.0  # monotonic time until which nothing is sent

    async def warm_up(self) -> None:
        """Open the connection and load the scripts. Best effort: without Valkey the process serves anyway."""
        try:
            async with asyncio.timeout(WARM_UP):
                for script in self._scripts:
                    await self._client.script_load(script.source)
        except (TimeoutError, RedisError, OSError) as exc:
            logger.warning("valkey is not reachable at start", extra={"error": type(exc).__name__})

    async def evalsha(self, script: Script, keys: Sequence[str], args: Sequence[Any]) -> Any:
        return await self.run("EVALSHA", self._scripts[script], len(keys), *keys, *args)

    async def run(self, *args: Any) -> Any:
        """The reply to the command `args`; `ValkeyUnavailable` when there is none."""
        if self._is_open():
            raise ValkeyUnavailable("breaker_open")
        command = _Command(args, asyncio.get_running_loop().create_future(), self._clock)
        self._queue.append(command)
        if self._sender is None:  # it starts on the next turn of the loop, with all that this turn queues
            # An empty context: the sender works for every request, so it must not carry the first one's trace or
            # request id into the others' pipelines.
            self._sender = asyncio.create_task(self._drain(), context=contextvars.Context())
            self._sender.add_done_callback(self._stopped)
        return await command.reply  # a request that leaves cancels its own reply, never the pipeline

    def _is_open(self) -> bool:
        return time.monotonic() < self._open_until

    async def _drain(self) -> None:
        while self._queue:
            if self._is_open():  # what is queued fails at once
                _fail(self._queue, "breaker_open")
                self._queue.clear()
                break
            self._batch = self._next_batch()
            if self._batch:
                await self._send(self._batch)
        self._sender = None

    def _stopped(self, sender: asyncio.Task[None]) -> None:
        """A sender cancelled (the loop is closing), even before it started, or broken leaves nobody waiting."""
        if sender.cancelled() or sender.exception() is not None:
            _fail([*self._batch, *self._queue], "sender_stopped")
            self._queue.clear()
            self._sender = None

    def _next_batch(self) -> list[_Command]:
        batch: list[_Command] = []
        while self._queue and len(batch) < self._cap:
            command = self._queue.popleft()
            if command.reply.done():  # its request left
                continue
            if self._clock - command.queued_at > self._max_wait:
                _fail([command], "queue_timeout")
                continue
            batch.append(command)
        return batch

    async def _send(self, batch: list[_Command]) -> None:
        exchange = asyncio.ensure_future(self._exchange([command.args for command in batch]))
        exchange.add_done_callback(_retrieve)
        try:
            replies = await self._answer(exchange)
        except Exception as exc:  # noqa: BLE001 - whatever it is, every request goes on without Valkey
            self._failures += 1
            self._cap = max(MIN_COMMANDS, self._cap // 2)
            if self._failures >= self._trip_after:
                self._open_until = time.monotonic() + self._open_for
            _fail(batch, type(exc).__name__)
            return
        self._failures = 0
        self._cap = min(MAX_COMMANDS, self._cap + GROWTH)
        for command, reply in zip(batch, replies, strict=True):
            if isinstance(reply, Exception):
                _fail([command], type(reply).__name__)
            elif not command.reply.done():
                command.reply.set_result(reply)

    async def _answer(self, exchange: asyncio.Future[list[Any]]) -> list[Any]:
        """The replies, or TimeoutError once the budget is used. A wait the loop ended late counts as one tick,
        and never as the last one, because its replies may be there unread; twice the budget always ends it."""
        tick = self._timeout / _TICKS
        used, late = 0.0, False
        while used < self._timeout or (late and used < 2 * self._timeout):
            started = time.perf_counter()  # finer than the loop's clock, which on Windows ends short waits early
            await asyncio.wait({exchange}, timeout=tick)
            elapsed = time.perf_counter() - started
            late = elapsed > 2 * tick
            used += min(elapsed, tick)
            self._clock += min(elapsed, tick)
            if exchange.done():
                return exchange.result()
        raise TimeoutError

    async def _exchange(self, batch: list[tuple[Any, ...]]) -> list[Any]:
        replies = await self._execute(batch)
        forgotten = [index for index, reply in enumerate(replies) if isinstance(reply, NoScriptError)]
        if forgotten:
            for script in self._scripts:
                await self._client.script_load(script.source)
            for index, reply in zip(forgotten, await self._execute([batch[i] for i in forgotten]), strict=True):
                replies[index] = reply
        return replies

    async def _execute(self, batch: list[tuple[Any, ...]]) -> list[Any]:
        # `execute_command`, not redis-py's Script objects: in a pipeline those ask SCRIPT EXISTS first, one more
        # round trip.
        async with self._client.pipeline(transaction=False) as pipe:
            for args in batch:
                pipe.execute_command(*args)
            return list(await pipe.execute(raise_on_error=False))


def _fail(commands: Iterable[_Command], reason: str) -> None:
    for command in commands:
        if not command.reply.done():
            command.reply.set_exception(ValkeyUnavailable(reason))


def _retrieve(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()  # a late failure of a pipeline nobody waits for: not an unhandled-error warning
