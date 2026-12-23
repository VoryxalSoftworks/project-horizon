"""Per-user, per-key and per-tenant rate limits in Valkey (09-api-design §3.7).

Each request spends tokens from two buckets at once: the caller's (600 a minute for a user, 1,200 for an API key by
default) and the tenant's (6,000 a minute, users and keys together, so one tenant cannot take the whole API).
Buckets refill continuously. One Lua script checks
and spends both atomically, in one round trip, with the server's clock; both keys share a hash tag, so the
script stays valid on a Valkey cluster. A route that costs more declares it (`cost(10)`).

Every response carries `RateLimit-Limit`, `RateLimit-Remaining` and `RateLimit-Reset` (seconds until the
tighter bucket is full again). Over the limit: `429 rate_limited` with `Retry-After`, and nothing is spent.

Checks go to Valkey through one `CommandBatcher` (`horizon.core.valkey`): pipelines of at most 100 checks, one
after the other on one connection, so a burst of requests never opens a connection per request.

Valkey that does not answer a pipeline within `TIMEOUT` of its own time does not stop the API: its requests pass
without headers (fail open), their spans say so, and a warning is logged at most once per `WARN_EVERY`. Time the
API itself is busy (event-loop lag) does not count, so the limits are not turned off exactly under load. After
three failed pipelines in a row checks are skipped for a second, then one pipeline probes Valkey: a burst does not
wait on a Valkey that is down. Keys follow the cache's tenant prefix (08 §4.2): `t:{<tenant>}:rl:…`,
where the braces are also the cluster hash tag.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from opentelemetry import trace
from redis.asyncio import Redis
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from horizon.core.http.errors import RateLimited, raises
from horizon.core.http.identity import Identity, RequestIdentity
from horizon.core.valkey import CommandBatcher, Script, ValkeyUnavailable

TIMEOUT = 0.1  # seconds Valkey has to answer a pipeline
WAIT_LIMIT = 0.75  # seconds of Valkey's time a check may wait for its turn (2,000 need 0.1; 0.6 on a busy machine)
WARN_EVERY = 10.0  # seconds
COST_KEY = "x-rate-cost"
_STATE_HEADERS = "rate_limit_headers"
logger = logging.getLogger("horizon.http.rate_limits")

# KEYS: the buckets. ARGV[1]: cost; then, per bucket, its capacity and its refill in tokens per millisecond.
# Returns 1 or 0 (allowed), then per bucket: tokens left (floored), ms until full, ms until `cost` is there.
_SCRIPT = Script("""
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local cost = tonumber(ARGV[1])
local allowed = 1
local tokens = {}
for i = 1, #KEYS do
  local capacity = tonumber(ARGV[2 * i])
  local rate = tonumber(ARGV[2 * i + 1])
  local bucket = redis.call('HMGET', KEYS[i], 'tokens', 'ts')
  local left = tonumber(bucket[1]) or capacity
  local ts = tonumber(bucket[2]) or now
  left = math.min(capacity, left + math.max(0, now - ts) * rate)
  tokens[i] = left
  if left < cost then allowed = 0 end
end
local reply = {allowed}
for i = 1, #KEYS do
  local capacity = tonumber(ARGV[2 * i])
  local rate = tonumber(ARGV[2 * i + 1])
  local left = tokens[i]
  if allowed == 1 then
    left = left - cost
    local full = math.ceil((capacity - left) / rate)
    redis.call('HSET', KEYS[i], 'tokens', tostring(left), 'ts', now)
    redis.call('PEXPIRE', KEYS[i], full + 1000)
  end
  table.insert(reply, math.floor(left))
  table.insert(reply, math.ceil((capacity - left) / rate))
  table.insert(reply, math.max(0, math.ceil((cost - left) / rate)))
end
return reply
""")


@dataclass(frozen=True, slots=True)
class Bucket:
    left: int
    full_in_ms: int
    retry_in_ms: int
    capacity: int


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    buckets: tuple[Bucket, ...]  # the caller's, then the tenant's

    def headers(self, cost: int = 1) -> dict[str, str]:
        """For the bucket that refused the request, or else the one with the smallest share left."""
        refusing = [bucket for bucket in self.buckets if bucket.left < cost] if not self.allowed else []
        tight = refusing[0] if refusing else min(self.buckets, key=lambda bucket: bucket.left / bucket.capacity)
        return {
            "RateLimit-Limit": str(tight.capacity),
            "RateLimit-Remaining": str(max(0, tight.left)),
            "RateLimit-Reset": str(math.ceil(tight.full_in_ms / 1000)),
        }

    def retry_after(self) -> int:
        """Seconds until every bucket holds the cost again (at least 1)."""
        return max(1, math.ceil(max(bucket.retry_in_ms for bucket in self.buckets) / 1000))


class RateLimiter:
    def __init__(self, cache: Redis, *, user_per_minute: int, key_per_minute: int, tenant_per_minute: int) -> None:
        self._commands = CommandBatcher(cache, scripts=(_SCRIPT,), timeout=TIMEOUT, max_wait=WAIT_LIMIT)
        self._user, self._key, self._tenant = user_per_minute, key_per_minute, tenant_per_minute
        self._warned_at = -math.inf

    async def warm_up(self) -> None:
        """Open the connection to Valkey before the first requests (best effort)."""
        await self._commands.warm_up()

    async def check(self, identity: RequestIdentity, cost: int = 1) -> Decision | None:
        """Spend `cost` from the caller's buckets. None when Valkey did not answer in time (fail open)."""
        limits = (self._key if identity.is_key else self._user, self._tenant)
        if cost > min(limits):
            raise ValueError("a route costs more than a bucket holds: it could never run")
        tenant = identity.tenant.tenant_id
        kind = "k" if identity.is_key else "u"
        keys = [f"t:{{{tenant}}}:rl:{kind}:{identity.user_id}", f"t:{{{tenant}}}:rl:t"]
        args: list[Any] = [cost]
        for per_minute in limits:
            args += [per_minute, per_minute / 60_000]
        try:
            reply = await self._commands.evalsha(_SCRIPT, keys, args)
        except ValkeyUnavailable as exc:
            self._fail_open(exc.reason)
            return None
        buckets = tuple(
            Bucket(int(reply[1 + 3 * i]), int(reply[2 + 3 * i]), int(reply[3 + 3 * i]), limits[i])
            for i in range(len(limits))
        )
        return Decision(allowed=reply[0] == 1, buckets=buckets)

    def _fail_open(self, reason: str) -> None:
        trace.get_current_span().set_attribute("rate_limit.skipped", True)
        now = time.monotonic()
        if now - self._warned_at >= WARN_EVERY:
            self._warned_at = now
            logger.warning("rate limits skipped: the cache did not answer", extra={"error": reason})


def cost(tokens: int) -> dict[str, int]:
    """`openapi_extra` of a route that costs more than one request: `@router.post(..., openapi_extra=cost(10))`."""
    if tokens < 1:
        raise ValueError("a route costs at least one token")
    return {COST_KEY: tokens}


@raises(RateLimited)
async def rate_limit(request: Request, identity: Identity) -> None:
    """Spend the route's cost from the caller's buckets; `429 rate_limited` when either is short."""
    limiter: RateLimiter | None = getattr(request.app.state, "rate_limiter", None)
    if limiter is None:
        return  # no cache configured (local tools, tests): nothing to limit with
    route = request.scope.get("route")
    extra = getattr(route, "openapi_extra", None) or {}
    tokens = int(extra.get(COST_KEY, 1))
    decision = await limiter.check(identity, tokens)
    if decision is None:
        return
    headers = decision.headers(tokens)
    request.state.rate_limit_headers = headers
    if not decision.allowed:
        raise RateLimited("rate limit exceeded", retry_after=decision.retry_after(), headers=headers)


class RateLimitHeadersMiddleware:
    """Adds the `RateLimit-*` headers `rate_limit` computed to whatever response the route produced."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_limits(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = scope.get("state", {}).get(_STATE_HEADERS)
                if headers:
                    mutable = MutableHeaders(scope=message)
                    for name, value in headers.items():
                        mutable[name] = value
            await send(message)

        await self.app(scope, receive, send_with_limits)
