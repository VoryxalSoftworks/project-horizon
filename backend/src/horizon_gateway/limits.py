"""Backpressure and per-agent request limits of one gateway process (issue #103).

The gateway has no Valkey (ADR-0014), so these limits are each process's own; the per-tenant quotas, which must
hold across processes, are counted in PostgreSQL (`ingestion.request_agent_upload`).

- `Admission` serves at most `gateway_max_in_flight` requests at once. One more is answered `503
  gateway_overloaded` with `Retry-After` before any work: an agent keeps its extract in its local buffer and
  sends it later (03-integrations §3.1), so a busy gateway slows agents down instead of queueing in memory.
  Health and readiness probes are never turned away.
- `AgentRequests` gives each agent `gateway_agent_requests_per_minute` requests, refilled continuously; over it,
  `429 rate_limited` with `Retry-After`. Enrolment, which has no certificate yet, is counted the same way per
  source address (`gateway_enrolments_per_minute`).
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable

from starlette.types import ASGIApp, Receive, Scope, Send

from horizon.core.errors import HorizonError
from horizon.core.http.errors import RateLimited
from horizon.core.http.problems import problem

RETRY_AFTER_SECONDS = 5
MAX_AGENTS = 10_000  # buckets kept: the least recently used goes first
UNGATED_PATHS = frozenset({"/healthz", "/readyz"})


class GatewayOverloaded(HorizonError):
    code = "gateway_overloaded"
    status = 503
    title = "Gateway busy"


class Admission:
    """ASGI middleware: at most `limit` HTTP requests in progress; the next is refused at once."""

    def __init__(self, app: ASGIApp, *, limit: int) -> None:
        self.app = app
        self.limit = limit
        self.in_flight = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in UNGATED_PATHS:
            await self.app(scope, receive, send)
            return
        if self.in_flight >= self.limit:
            response = problem(
                GatewayOverloaded,
                detail="the gateway is at capacity; send the batch again later",
                instance=scope["path"],
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            )
            await response(scope, receive, send)
            return
        self.in_flight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.in_flight -= 1


class AgentRequests:
    """A token bucket per agent (or per source address): `per_minute` tokens, refilled continuously. One event
    loop, so no lock."""

    def __init__(self, per_minute: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.capacity = float(per_minute)
        self.rate = per_minute / 60.0
        self._clock = clock
        self._buckets: OrderedDict[Hashable, tuple[float, float]] = OrderedDict()

    def spend(self, agent_id: Hashable) -> None:
        """Spend one request of the agent's, or raise `RateLimited` and spend nothing."""
        now = self._clock()
        tokens, then = self._buckets.pop(agent_id, (self.capacity, now))
        tokens = min(self.capacity, tokens + (now - then) * self.rate)
        if tokens < 1:
            self._keep(agent_id, tokens, now)
            raise RateLimited(
                "the agent sent too many requests", retry_after=math.ceil((1 - tokens) / self.rate), headers={}
            )
        self._keep(agent_id, tokens - 1, now)

    def _keep(self, agent_id: Hashable, tokens: float, now: float) -> None:
        self._buckets[agent_id] = (tokens, now)
        while len(self._buckets) > MAX_AGENTS:
            self._buckets.popitem(last=False)
