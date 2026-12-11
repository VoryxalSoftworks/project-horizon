"""The tenant-scoped cache in Valkey (08-multi-tenancy-and-security §4.2).

A `CachedResource` names a kind of value (its type and TTL); `TenantCache.get` returns a tenant's cached value
or loads it, and `TenantCache.invalidate` drops every cached value of a resource for one tenant. Both take a
`TenantContext`: there is no way to read or write a key without one.

Isolation:

- Every key starts with the tenant's prefix, built here from the context: `t:{<tenant>}:c:<resource>:…`. The
  braces are the cluster hash tag, as for the rate limits. The caller's key parts are hashed (SHA-256), so no
  caller text appears in a key: it cannot forge a separator or another tenant's prefix, and keys stay short.
- Every value is an envelope `{"t": <tenant>, "v": <payload>}`. A read whose envelope names another tenant is
  a miss, and is logged as a security warning: it means a key was built wrongly or written by other code.

Invalidation without races. Each (tenant, resource) has a generation: a random token in the key
`t:{<tenant>}:c:<resource>:gen`, part of every value key. A read gets the generation and the value in one
round trip (one script). A miss stores what it loaded only if the generation is still the one it read.
`invalidate` replaces the generation, after the write that changed the data has committed (a read that ran
before the commit cannot store under the new generation, and old values just expire). A generation lost to
eviction or expiry is replaced by a new random one, never reset to an old value, so an old value can never
come back. Invalidating never scans or deletes keys, whatever their number.

Scale and failure:

- Concurrent misses of one key in a process share one load.
- TTLs are jittered (±10 %) so values cached together do not expire together, and at most `MAX_TTL`: the
  cache holds rebuildable data only, briefly.
- A value whose envelope exceeds `MAX_VALUE` bytes is not cached: Valkey serves commands one at a time.
- The commands of one event-loop tick go to Valkey as one pipeline: a burst of requests costs one round trip
  and one connection, not one each (per-request calls exhausted the pool, and every request bypassed the
  cache exactly under load). A pipeline that fails or takes over `TIMEOUT` from its send is bypassed: the
  values come from `load`, the span says so, and a warning is logged at most once per `WARN_EVERY`. Giving up
  never cancels the pipeline (redis-py drops a connection cancelled mid-command: a slow Valkey would then get a
  storm of reconnections); it ends within the client's socket timeout. After `TRIP_AFTER` failed pipelines in
  a row the cache is skipped for `OPEN_FOR` (no 50 ms wait per request while Valkey is down), then one pipeline
  probes it. A failed `invalidate` leaves the old value for at most its TTL.
- Disabled (`HORIZON_CACHE_ENABLED=false`, or no cache configured), every `get` loads and `invalidate` does
  nothing; callers behave the same either way.

Spans carry `cache.resource` and `cache.outcome` (hit, miss, bypass, skipped); never keys or values.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from opentelemetry import trace
from pydantic import TypeAdapter
from redis.asyncio import Redis
from redis.exceptions import NoScriptError, RedisError

from horizon.core.tenancy import TenantContext

DEFAULT_TTL = 60.0  # seconds
MAX_TTL = 3600.0  # seconds; longer is refused
MAX_VALUE = 256 * 1024  # bytes of envelope
TIMEOUT = 0.05  # seconds Valkey has to answer a pipeline, from its send; then the requests load from the source
TRIP_AFTER = 3  # failed pipelines in a row that open the breaker
OPEN_FOR = 1.0  # seconds the cache is skipped once the breaker is open
WAIT_LIMIT = 1.0  # seconds a request waits at most, whatever happens to its pipeline (a safety bound)
WARN_EVERY = 60.0  # seconds between warnings about a failing cache
GENERATION_TTL = 86_400  # seconds; a lost generation is replaced by a new one, which only orphans old values

logger = logging.getLogger("horizon.cache")

# KEYS[1] generation key. ARGV: a fresh generation (used when none exists), the value key's prefix and suffix.
# Returns {generation, value or false}.
_READ = """
local generation = redis.call('GET', KEYS[1])
if not generation then
  generation = ARGV[1]
  redis.call('SET', KEYS[1], generation, 'EX', tonumber(ARGV[4]))
end
return {generation, redis.call('GET', ARGV[2] .. generation .. ARGV[3])}
"""
# KEYS[1] generation key. ARGV: the generation the value was loaded under, the value key, the value, TTL in ms.
_STORE = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
  return 0
end
redis.call('SET', ARGV[2], ARGV[3], 'PX', tonumber(ARGV[4]))
return 1
"""


@dataclass(frozen=True)
class CachedResource[T]:
    """A kind of cached value: its name (part of every key), its type and how long it is kept."""

    name: str
    type: TypeAdapter[T]
    ttl: float = DEFAULT_TTL

    def __post_init__(self) -> None:
        if not self.name or not all(char.isalnum() or char in "._-" for char in self.name):
            raise ValueError("a resource name is letters, digits, '.', '_' or '-'")
        if not 0 < self.ttl <= MAX_TTL:
            raise ValueError(f"a cache TTL is above 0 and at most {MAX_TTL:.0f} s")


@dataclass
class _Scripts:
    read: str = field(default_factory=lambda: hashlib.sha1(_READ.encode(), usedforsecurity=False).hexdigest())
    store: str = field(default_factory=lambda: hashlib.sha1(_STORE.encode(), usedforsecurity=False).hexdigest())


class TenantCache:
    """The process's tenant-scoped cache. `client` None or `enabled` False: a pass-through."""

    def __init__(self, client: Redis | None, *, enabled: bool = True) -> None:
        self._client = client if enabled else None
        self._scripts = _Scripts()
        self._loading: dict[tuple[str, str, bytes], asyncio.Future[Any]] = {}
        self._warned_at: float | None = None
        self._queued: list[_Command] = []
        self._failures = 0  # failed pipelines in a row
        self._open_until = 0.0  # monotonic time until which the cache is skipped
        self._sending: set[asyncio.Task[None]] = set()

    @property
    def enabled(self) -> bool:
        return self._client is not None

    async def get[T](
        self, resource: CachedResource[T], context: TenantContext, *parts: str, load: Callable[[], Awaitable[T]]
    ) -> T:
        """The tenant's cached value of `resource` for `parts`, or `load()`'s, which is then cached."""
        tenant = _tenant_of(context)
        span = trace.get_current_span()
        span.set_attribute("cache.resource", resource.name)
        if self._client is None:
            return await load()
        digest = hashlib.sha256(json.dumps(parts).encode()).digest()  # unambiguous: ("a,b",) is not ("a", "b")
        flight = (resource.name, tenant, digest)
        waiting = self._loading.get(flight)
        if waiting is not None:  # another request of this process is loading the same value
            span.set_attribute("cache.outcome", "shared")
            try:
                return await asyncio.shield(waiting)
            except _LoaderGone:  # that request was cancelled (its client left): load for this one
                return await self.get(resource, context, *parts, load=load)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._loading[flight] = future
        try:
            value = await self._get(resource, tenant, digest, load, span)
        except BaseException as exc:
            if not future.done():
                future.set_exception(_LoaderGone() if isinstance(exc, asyncio.CancelledError) else exc)
                future.exception()  # retrieved: followers re-raise it, and no warning if there are none
            raise
        else:
            future.set_result(value)
            return value
        finally:
            del self._loading[flight]

    async def invalidate(self, resource: CachedResource[Any], context: TenantContext) -> None:
        """Drop every cached value of `resource` for the context's tenant. Call it after the write commits."""
        tenant = _tenant_of(context)
        if self._client is None:
            return
        generation_key = _prefix(tenant, resource) + "gen"
        await self._run(_Command("SET", (generation_key, secrets.token_hex(8), "EX", GENERATION_TTL)))

    async def _get[T](
        self,
        resource: CachedResource[T],
        tenant: str,
        digest: bytes,
        load: Callable[[], Awaitable[T]],
        span: trace.Span,
    ) -> T:
        prefix = _prefix(tenant, resource)
        suffix = ":" + digest.hex()[:40]
        reply = await self._run(
            self._evalsha("read", [prefix + "gen"], [secrets.token_hex(8), prefix, suffix, GENERATION_TTL])
        )
        if reply is None:
            span.set_attribute("cache.outcome", "bypass")
            return await load()
        generation, raw = reply[0], reply[1]
        if raw:
            cached = self._unwrap(resource, tenant, raw)
            if cached is not _MISS:
                span.set_attribute("cache.outcome", "hit")
                return cached  # type: ignore[return-value]
        value = await load()
        envelope = self._wrap(resource, tenant, value)
        if len(envelope) > MAX_VALUE:
            span.set_attribute("cache.outcome", "skipped")
            return value
        ttl_ms = int(resource.ttl * random.uniform(0.9, 1.1) * 1000)  # noqa: S311 - jitter, not a secret
        key = prefix + _text(generation) + suffix
        await self._run(self._evalsha("store", [prefix + "gen"], [_text(generation), key, envelope, ttl_ms]))
        span.set_attribute("cache.outcome", "miss")
        return value

    def _wrap[T](self, resource: CachedResource[T], tenant: str, value: T) -> bytes:
        return _head(tenant) + resource.type.dump_json(value) + b"}"

    def _unwrap[T](self, resource: CachedResource[T], tenant: str, raw: bytes | str) -> T | object:
        """The value, parsed once (pydantic, in Rust); _MISS for another tenant's value or a corrupt one."""
        data = raw.encode() if isinstance(raw, str) else raw
        head = _head(tenant)
        if not (data.startswith(head) and data.endswith(b"}")):
            if _names_another_tenant(data, tenant):  # the slow path, only for a value this code did not write
                logger.warning("cache value of another tenant ignored", extra={"resource": resource.name})
            return _MISS
        try:
            return resource.type.validate_json(data[len(head) : -1])
        except ValueError:  # an older shape of the value, or a corrupt one: load it again
            return _MISS

    def _evalsha(self, name: str, keys: list[str], args: list[Any]) -> _Command:
        sha = getattr(self._scripts, name)
        return _Command("EVALSHA", (sha, len(keys), *keys, *args))

    async def _run(self, command: _Command) -> Any:
        """The command's reply, sent with the other commands of this tick; None when its pipeline failed or was
        slower than TIMEOUT (then the caller bypasses the cache)."""
        if time.monotonic() < self._open_until:  # Valkey is down: skip it without waiting
            trace.get_current_span().set_attribute("cache.error", "breaker_open")
            return None
        loop = asyncio.get_running_loop()
        command.reply = loop.create_future()
        self._queued.append(command)
        if len(self._queued) == 1:
            loop.call_soon(self._flush)
        try:
            async with asyncio.timeout(WAIT_LIMIT):
                return await asyncio.shield(command.reply)  # a request giving up never cancels the pipeline
        except (TimeoutError, RedisError, OSError) as exc:
            self._warn(type(exc).__name__)
            return None

    def _flush(self) -> None:
        batch, self._queued = self._queued, []
        task = asyncio.ensure_future(self._send(batch))
        self._sending.add(task)  # keep a reference until it ends
        task.add_done_callback(self._sending.discard)

    async def _send(self, batch: list[_Command]) -> None:
        exchange = asyncio.ensure_future(self._exchange(batch))
        try:
            async with asyncio.timeout(TIMEOUT):  # from the send: Valkey's time, not the event loop's backlog
                replies = await asyncio.shield(exchange)  # not cancelled: that would drop its connection
        except (TimeoutError, RedisError, OSError) as exc:
            exchange.add_done_callback(_retrieve)
            self._failed()
            for command in batch:
                if not command.reply.done():
                    command.reply.set_exception(exc)
                    command.reply.exception()  # retrieved: its waiter may have given up already
            return
        self._failures, self._open_until = 0, 0.0
        for command, reply in zip(batch, replies, strict=True):
            if command.reply.done():
                continue
            if isinstance(reply, Exception):
                command.reply.set_exception(reply)
                command.reply.exception()
            else:
                command.reply.set_result(reply)

    async def _exchange(self, batch: list[_Command]) -> list[Any]:
        """The batch's replies. A restarted or failed-over Valkey forgot the scripts: they are loaded again and
        only the commands that got NOSCRIPT are resent (NOSCRIPT ran nothing, so resending is safe)."""
        assert self._client is not None
        replies = await self._execute(batch)
        forgotten = [index for index, reply in enumerate(replies) if isinstance(reply, NoScriptError)]
        if forgotten:
            for source in (_READ, _STORE):
                await self._client.script_load(source)
            for index, reply in zip(forgotten, await self._execute([batch[i] for i in forgotten]), strict=True):
                replies[index] = reply
        return replies

    def _failed(self) -> None:
        self._failures += 1
        if self._failures >= TRIP_AFTER:  # open; the first pipeline after OPEN_FOR probes Valkey
            self._open_until = time.monotonic() + OPEN_FOR

    async def _execute(self, batch: list[_Command]) -> list[Any]:
        assert self._client is not None
        # `execute_command` on the pipeline, not `pipe.evalsha` through Script objects: those make the pipeline
        # send SCRIPT EXISTS first, one more round trip per batch.
        pipe = self._client.pipeline(transaction=False)
        for command in batch:
            pipe.execute_command(command.name, *command.args)
        return list(await pipe.execute(raise_on_error=False))

    def _warn(self, error: str) -> None:
        trace.get_current_span().set_attribute("cache.error", error)
        now = time.monotonic()
        if self._warned_at is None or now - self._warned_at >= WARN_EVERY:
            self._warned_at = now
            logger.warning("cache bypassed: Valkey did not answer", extra={"error": error})


_MISS = object()
_HEAD_START = b'{"t":"'  # the exact bytes `_wrap` writes


def _names_another_tenant(data: bytes, tenant: str) -> bool:
    try:
        envelope = json.loads(data)
    except ValueError:
        return False
    return isinstance(envelope, dict) and "t" in envelope and envelope["t"] != tenant


def _head(tenant: str) -> bytes:
    """The envelope up to the payload. Tenant ids are UUIDs: no character to escape."""
    return _HEAD_START + tenant.encode() + b'","v":'


@dataclass(eq=False)
class _Command:
    """One Valkey command of a pipeline, and the future its request waits on."""

    name: str
    args: tuple[Any, ...]
    reply: asyncio.Future[Any] = field(init=False)


class _LoaderGone(Exception):
    """The request loading a value was cancelled; the ones waiting on it load for themselves."""


def _tenant_of(context: TenantContext) -> str:
    if not isinstance(context, TenantContext):
        raise TypeError("the cache needs a TenantContext")
    return str(context.tenant_id)


def _prefix(tenant: str, resource: CachedResource[Any]) -> str:
    return f"t:{{{tenant}}}:c:{resource.name}:"


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _retrieve(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()  # a late failure of a pipeline nobody waits for: not an unhandled-error warning
