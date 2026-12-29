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
- Commands go to Valkey through one `CommandBatcher` (`horizon.core.valkey`): pipelines of at most 100 commands,
  one after the other on one connection, so a burst of requests never exhausts the pool. A pipeline that fails or
  takes over `TIMEOUT` of Valkey's time is bypassed: the values come from `load`, the span says so, and a warning
  is logged at most once per `WARN_EVERY`. After `TRIP_AFTER` failed pipelines in a row the cache is skipped for
  `OPEN_FOR` (no wait per request while Valkey is down), then one pipeline probes it. A failed `invalidate` leaves
  the old value for at most its TTL.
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
from dataclasses import dataclass
from typing import Any

from opentelemetry import trace
from pydantic import TypeAdapter
from redis.asyncio import Redis

from horizon.core.tenancy import TenantContext
from horizon.core.valkey import CommandBatcher, Script, ValkeyUnavailable

DEFAULT_TTL = 60.0  # seconds
MAX_TTL = 3600.0  # seconds; longer is refused
JITTER = 0.1  # the share of its TTL by which a value lives shorter or longer
MAX_VALUE = 256 * 1024  # bytes of envelope
TIMEOUT = 0.05  # seconds Valkey has to answer a pipeline; then its requests load from the source
TRIP_AFTER = 3  # failed pipelines in a row that open the breaker
OPEN_FOR = 1.0  # seconds the cache is skipped once the breaker is open
WAIT_LIMIT = 0.75  # seconds of Valkey's time a command may wait for its turn (2,000 need 0.1; 0.5 on a busy machine)
WARN_EVERY = 60.0  # seconds between warnings about a failing cache
GENERATION_TTL = 86_400  # seconds; a lost generation is replaced by a new one, which only orphans old values

logger = logging.getLogger("horizon.cache")

# KEYS[1] generation key. ARGV: a fresh generation (used when none exists), the value key's prefix and suffix.
# Returns {generation, value or false}.
_READ = Script("""
local generation = redis.call('GET', KEYS[1])
if not generation then
  generation = ARGV[1]
  redis.call('SET', KEYS[1], generation, 'EX', tonumber(ARGV[4]))
end
return {generation, redis.call('GET', ARGV[2] .. generation .. ARGV[3])}
""")
# KEYS[1] generation key. ARGV: the generation the value was loaded under, the value key, the value, TTL in ms.
_STORE = Script("""
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
  return 0
end
redis.call('SET', ARGV[2], ARGV[3], 'PX', tonumber(ARGV[4]))
return 1
""")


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


class TenantCache:
    """The process's tenant-scoped cache. `client` None or `enabled` False: a pass-through."""

    def __init__(self, client: Redis | None, *, enabled: bool = True) -> None:
        self._commands = (
            CommandBatcher(
                client,
                scripts=(_READ, _STORE),
                timeout=TIMEOUT,
                max_wait=WAIT_LIMIT,
                trip_after=TRIP_AFTER,
                open_for=OPEN_FOR,
            )
            if client is not None and enabled
            else None
        )
        self._loading: dict[tuple[str, str, bytes], asyncio.Future[Any]] = {}
        self._warned_at: float | None = None

    @property
    def enabled(self) -> bool:
        return self._commands is not None

    async def warm_up(self) -> None:
        """Open the connection to Valkey before the first requests (best effort)."""
        if self._commands is not None:
            await self._commands.warm_up()

    async def get[T](
        self, resource: CachedResource[T], context: TenantContext, *parts: str, load: Callable[[], Awaitable[T]]
    ) -> T:
        """The tenant's cached value of `resource` for `parts`, or `load()`'s, which is then cached."""
        tenant = _tenant_of(context)
        span = trace.get_current_span()
        span.set_attribute("cache.resource", resource.name)
        if self._commands is None:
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
            value = await self._get(self._commands, resource, tenant, digest, load, span)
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
        if self._commands is None:
            return
        generation_key = _prefix(tenant, resource) + "gen"
        await self._answer(self._commands.run("SET", generation_key, secrets.token_hex(8), "EX", GENERATION_TTL))

    async def _get[T](
        self,
        commands: CommandBatcher,
        resource: CachedResource[T],
        tenant: str,
        digest: bytes,
        load: Callable[[], Awaitable[T]],
        span: trace.Span,
    ) -> T:
        prefix = _prefix(tenant, resource)
        suffix = ":" + digest.hex()[:40]
        reply = await self._answer(
            commands.evalsha(_READ, [prefix + "gen"], [secrets.token_hex(8), prefix, suffix, GENERATION_TTL])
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
        ttl_ms = int(resource.ttl * random.uniform(1 - JITTER, 1 + JITTER) * 1000)  # noqa: S311 - jitter, not a secret
        key = prefix + _text(generation) + suffix
        await self._answer(commands.evalsha(_STORE, [prefix + "gen"], [_text(generation), key, envelope, ttl_ms]))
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

    async def _answer(self, reply: Awaitable[Any]) -> Any:
        """The command's reply; None when Valkey did not give one (then the caller bypasses the cache)."""
        try:
            return await reply
        except ValkeyUnavailable as exc:
            trace.get_current_span().set_attribute("cache.error", exc.reason)
            self._warn(exc.reason)
            return None

    def _warn(self, error: str) -> None:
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
