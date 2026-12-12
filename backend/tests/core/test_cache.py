"""The tenant-scoped cache against the local Valkey (08-multi-tenancy-and-security §4.2, §5). Each test uses
new tenants, so tests never share keys."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from pydantic import TypeAdapter
from redis.asyncio import Redis

from horizon.core import cache as cache_module
from horizon.core.cache import MAX_TTL, CachedResource, TenantCache
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext

THING: CachedResource[dict[str, int]] = CachedResource("test.thing", TypeAdapter(dict[str, int]), ttl=60)
TEXT: CachedResource[str] = CachedResource("test.text", TypeAdapter(str), ttl=60)


def tenant() -> TenantContext:
    return TenantContext(uuid.uuid4())


@asynccontextmanager
async def valkey() -> AsyncIterator[Redis]:
    client = Redis.from_url(load_settings().cache_url.get_secret_value())  # type: ignore[union-attr]
    try:
        yield client
    finally:
        await client.aclose()


class Source:
    """The system of record a cached value comes from, counting its loads."""

    def __init__(self, value: Any) -> None:
        self.value = value
        self.loads = 0

    async def load(self) -> Any:
        self.loads += 1
        return self.value


def run(scenario: Callable[[TenantCache, Redis], Awaitable[Any]], *, enabled: bool = True) -> Any:
    async def main() -> Any:
        async with valkey() as client:
            cache = TenantCache(client, enabled=enabled)
            await cache.warm_up()  # as the API does at start
            return await scenario(cache, client)

    return asyncio.run(main())


async def keys_of(
    client: Redis, context: TenantContext, *parts: str, resource: CachedResource[Any] = THING
) -> tuple[str, str] | None:
    """The generation and value keys of `parts`, when Valkey holds both. Built here as documented and read
    directly: a SCAN takes as long as the whole keyspace is large, whatever the test wrote."""
    prefix = f"t:{{{context.tenant_id}}}:c:{resource.name}:"
    generation = await client.get(prefix + "gen")
    if generation is None:
        return None
    value_key = f"{prefix}{generation.decode()}:{hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:40]}"
    return (prefix + "gen", value_key) if await client.exists(value_key) else None


@pytest.mark.integration
def test_a_tenant_never_sees_another_tenants_value() -> None:
    first, second = tenant(), tenant()

    async def scenario(cache: TenantCache, client: Redis) -> tuple[Any, ...]:
        mine, theirs = Source({"first": 1}), Source({"second": 2})
        await cache.get(THING, first, "same", "key", load=mine.load)  # warm as the first tenant
        read = await cache.get(THING, second, "same", "key", load=theirs.load)
        return (
            read,
            theirs.loads,
            await keys_of(client, first, "same", "key"),
            await keys_of(client, second, "same", "key"),
        )

    read, loads, first_keys, second_keys = run(scenario)
    assert (read, loads) == ({"second": 2}, 1)  # a miss for the second tenant, never the first one's value
    assert first_keys and second_keys and not set(first_keys) & set(second_keys)
    assert all(key.startswith(f"t:{{{first.tenant_id}}}:c:test.thing:") for key in first_keys)


@pytest.mark.integration
def test_a_value_naming_another_tenant_is_a_miss(caplog: pytest.LogCaptureFixture) -> None:
    victim, other = tenant(), tenant()

    async def scenario(cache: TenantCache, client: Redis) -> tuple[Any, int]:
        source = Source({"real": 1})
        await cache.get(THING, victim, "k", load=source.load)
        _, value_key = await keys_of(client, victim, "k") or ("", "")
        forged = json.dumps({"t": str(other.tenant_id), "v": {"forged": 1}})
        await client.set(value_key, forged)  # a value written for another tenant under this tenant's key
        return await cache.get(THING, victim, "k", load=source.load), source.loads

    with caplog.at_level(logging.WARNING, logger="horizon.cache"):
        value, loads = run(scenario)
    assert (value, loads) == ({"real": 1}, 2)
    assert any("another tenant" in record.getMessage() for record in caplog.records)


@pytest.mark.integration
def test_a_hit_does_not_load_and_invalidate_drops_it() -> None:
    context = tenant()

    async def scenario(cache: TenantCache, client: Redis) -> list[Any]:
        source = Source({"v": 1})
        seen = [await cache.get(THING, context, "k", load=source.load) for _ in range(3)]
        source.value = {"v": 2}  # the write commits...
        await cache.invalidate(THING, context)  # ...then invalidates
        seen.append(await cache.get(THING, context, "k", load=source.load))
        return [*seen, source.loads]

    assert run(scenario) == [{"v": 1}, {"v": 1}, {"v": 1}, {"v": 2}, 2]


@pytest.mark.integration
def test_a_load_older_than_a_write_is_not_stored() -> None:
    context = tenant()

    async def scenario(cache: TenantCache, client: Redis) -> tuple[Any, Any]:
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_old_read() -> dict[str, int]:
            started.set()
            await release.wait()
            return {"v": 1}  # read before the write committed

        reader = asyncio.create_task(cache.get(THING, context, "k", load=slow_old_read))
        await started.wait()
        await cache.invalidate(THING, context)  # the write commits while the read is in flight
        release.set()
        old = await reader
        fresh = await cache.get(THING, context, "k", load=Source({"v": 2}).load)
        return old, fresh

    old, fresh = run(scenario)
    assert old == {"v": 1}  # that request got what it read
    assert fresh == {"v": 2}  # but the old value was not cached for everyone else


@pytest.mark.integration
def test_concurrent_misses_load_once() -> None:
    context = tenant()

    async def scenario(cache: TenantCache, client: Redis) -> tuple[set[str], int]:
        loads = 0

        async def load() -> dict[str, int]:
            nonlocal loads
            loads += 1
            await asyncio.sleep(0.05)
            return {"v": 1}

        values = await asyncio.gather(*(cache.get(THING, context, "hot", load=load) for _ in range(100)))
        return {json.dumps(value) for value in values}, loads

    assert run(scenario) == ({'{"v": 1}'}, 1)


@pytest.mark.integration
def test_a_cancelled_loader_does_not_fail_the_waiting_requests() -> None:
    context = tenant()

    async def scenario(cache: TenantCache, client: Redis) -> Any:
        started = asyncio.Event()

        async def never() -> dict[str, int]:
            started.set()
            await asyncio.sleep(10)
            return {"never": 0}

        leader = asyncio.create_task(cache.get(THING, context, "k", load=never))
        await started.wait()
        follower = asyncio.create_task(cache.get(THING, context, "k", load=Source({"v": 1}).load))
        await asyncio.sleep(0)
        leader.cancel()  # its client went away
        return await follower

    assert run(scenario) == {"v": 1}


@pytest.mark.integration
def test_ttls_are_bounded_and_jittered() -> None:
    contexts = [tenant() for _ in range(20)]

    async def scenario(cache: TenantCache, client: Redis) -> list[int]:
        ttls = []
        for context in contexts:
            await cache.get(THING, context, "k", load=Source({"v": 1}).load)
            _, key = await keys_of(client, context, "k") or ("", "")
            ttls.append(await client.pttl(key))
        return ttls

    ttls = run(scenario)
    assert all(53_000 <= ttl <= 66_000 for ttl in ttls), ttls
    assert len(set(ttls)) > 1  # not all equal: values cached together expire apart
    with pytest.raises(ValueError, match="TTL"):
        CachedResource("test.long", TypeAdapter(int), ttl=MAX_TTL + 1)


@pytest.mark.integration
def test_an_oversized_value_is_not_cached() -> None:
    context = tenant()

    async def scenario(cache: TenantCache, client: Redis) -> int:
        source = Source("x" * (300 * 1024))
        for _ in range(2):
            await cache.get(TEXT, context, "big", load=source.load)
        return source.loads

    assert run(scenario) == 2


@pytest.mark.integration
def test_caller_text_never_appears_in_a_key() -> None:
    context, other = tenant(), tenant()
    hostile = f"x:}}t:{{{other.tenant_id}}}:c:test.thing:gen"

    async def scenario(cache: TenantCache, client: Redis) -> tuple[tuple[str, str] | None, int]:
        await cache.get(THING, context, hostile, load=Source({"v": 1}).load)
        return await keys_of(client, context, hostile), await client.exists(f"t:{{{other.tenant_id}}}:c:test.thing:gen")

    mine, theirs = run(scenario)
    assert mine is not None  # the value is at the key built from the hash of the caller's text...
    assert theirs == 0 and all("x:}" not in key for key in mine)  # ...and the text reached no key


@pytest.mark.integration
def test_a_lost_generation_never_brings_an_old_value_back() -> None:
    context = tenant()

    async def scenario(cache: TenantCache, client: Redis) -> list[Any]:
        source = Source({"v": 1})
        await cache.get(THING, context, "k", load=source.load)
        await client.delete(f"t:{{{context.tenant_id}}}:c:test.thing:gen")  # evicted under memory pressure
        source.value = {"v": 2}
        after = await cache.get(THING, context, "k", load=source.load)
        return [after, source.loads]

    assert run(scenario) == [{"v": 2}, 2]  # a new generation: the old value is orphaned, never served


@pytest.mark.integration
def test_a_cache_that_forgot_its_scripts_learns_them_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache_module, "TIMEOUT", 0.5)  # about the scripts, not the four round trips' latency
    context = tenant()

    async def scenario(cache: TenantCache, client: Redis) -> list[Any]:
        source = Source({"v": 1})
        await client.script_flush()  # a restarted or failed-over Valkey
        first = await cache.get(THING, context, "k", load=source.load)
        second = await cache.get(THING, context, "k", load=source.load)
        return [first, second, source.loads]

    assert run(scenario) == [{"v": 1}, {"v": 1}, 1]


@pytest.mark.integration
@pytest.mark.parametrize("enabled", [True, False])
def test_the_cache_on_or_off_gives_the_same_answers(enabled: bool) -> None:
    context = tenant()

    async def scenario(cache: TenantCache, client: Redis) -> list[Any]:
        source = Source({"v": 1})
        answers: list[Any] = [await cache.get(THING, context, "k", load=source.load)]
        source.value = {"v": 2}
        await cache.invalidate(THING, context)
        answers.append(await cache.get(THING, context, "k", load=source.load))
        answers.append(await cache.get(THING, context, "k", load=source.load))
        answers.append(await client.exists(f"t:{{{context.tenant_id}}}:c:test.thing:gen") == 0)
        return answers

    answers = run(scenario, enabled=enabled)
    assert answers[:3] == [{"v": 1}, {"v": 2}, {"v": 2}]
    assert answers[3] is (not enabled)  # disabled writes nothing to Valkey


def test_a_cache_that_hangs_is_bypassed_quickly(caplog: pytest.LogCaptureFixture) -> None:
    context = tenant()

    async def scenario() -> tuple[list[Any], float]:
        held: list[asyncio.StreamWriter] = []

        async def silent(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            held.append(writer)

        server = await asyncio.start_server(silent, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        client = Redis.from_url(f"redis://127.0.0.1:{port}/0", socket_connect_timeout=0.2, socket_timeout=0.2)
        try:
            cache = TenantCache(client)
            started = time.monotonic()
            values = [await cache.get(THING, context, "k", load=Source({"v": n}).load) for n in range(3)]
            await cache.invalidate(THING, context)
            return values, time.monotonic() - started
        finally:
            await client.aclose()
            for writer in held:
                writer.close()
            server.close()

    with caplog.at_level(logging.WARNING, logger="horizon.cache"):
        values, elapsed = asyncio.run(scenario())
    assert values == [{"v": 0}, {"v": 1}, {"v": 2}]  # from the source each time
    assert elapsed < 1.0  # 50 ms per call, not the socket timeouts
    assert len([r for r in caplog.records if r.name == "horizon.cache"]) == 1  # one warning, not one per call


def test_a_refused_cache_is_bypassed() -> None:
    async def scenario() -> Any:
        client = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
        try:
            return await TenantCache(client).get(THING, tenant(), "k", load=Source({"v": 1}).load)
        finally:
            await client.aclose()

    assert asyncio.run(scenario()) == {"v": 1}


def test_the_cache_needs_a_tenant_context() -> None:
    async def scenario() -> None:
        await TenantCache(None).get(THING, uuid.uuid4(), load=Source(1).load)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="TenantContext"):
        asyncio.run(scenario())


def test_resource_names_cannot_carry_separators() -> None:
    for name in ("", "a:b", "a}b", "a b"):
        with pytest.raises(ValueError, match="resource name"):
            CachedResource(name, TypeAdapter(int))


def test_the_budget_is_short() -> None:
    assert cache_module.TIMEOUT <= 0.05


@pytest.mark.integration
def test_a_burst_is_served_from_the_cache_on_one_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    # This test is about pipelining (hits, connections), not latency: `test_the_budget_is_short` pins TIMEOUT.
    # A pipeline of 1,000 commands takes 30-80 ms on a slow CPU under coverage (issue #203), so the
    # production budget would turn this into a hardware test.
    monkeypatch.setattr(cache_module, "TIMEOUT", 0.5)  # under WAIT_LIMIT
    contexts = [tenant() for _ in range(1000)]

    async def scenario(cache: TenantCache, client: Redis) -> tuple[int, int]:
        source = Source({"v": 1})
        await asyncio.gather(*(cache.get(THING, context, "k", load=source.load) for context in contexts))
        source.loads = 0
        await asyncio.gather(*(cache.get(THING, context, "k", load=source.load) for context in contexts))
        pool = client.connection_pool
        return source.loads, len(pool._available_connections) + len(pool._in_use_connections)

    loads, connections = run(scenario)
    assert loads == 0  # every one a hit: one request per connection used to exhaust the pool and bypass
    assert connections <= 2


@pytest.mark.integration
def test_key_parts_never_collide() -> None:
    context = tenant()

    async def scenario(cache: TenantCache, client: Redis) -> list[Any]:
        return [
            await cache.get(TEXT, context, *parts, load=Source(repr(parts)).load)
            for parts in (("a", "b"), ("a\x1fb",), ('a", "b',), ("ab",), ())
        ]

    values = run(scenario)
    assert len(set(values)) == len(values)  # each its own value, never another's


@pytest.mark.integration
def test_a_slow_cache_keeps_its_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache_module, "TIMEOUT", 0.000_001)  # every pipeline is given up on...
    monkeypatch.setattr(cache_module, "TRIP_AFTER", 10**6)  # ...and keeps being tried

    async def scenario(cache: TenantCache, client: Redis) -> int:
        async with valkey() as observer:
            before = int((await observer.info("stats"))["total_connections_received"])
            for _ in range(30):
                await cache.get(THING, tenant(), "k", load=Source({"v": 1}).load)
                await asyncio.sleep(0.02)  # the pipeline given up on still ends and returns its connection
            return int((await observer.info("stats"))["total_connections_received"]) - before

    assert run(scenario) <= 10  # cancelling dropped and reopened a connection per request: 30


def test_a_cache_that_is_down_is_skipped_until_a_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache_module, "OPEN_FOR", 0.3)

    async def scenario() -> tuple[int, int, int, float]:
        connections = 0
        held: list[asyncio.StreamWriter] = []

        async def silent(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal connections
            connections += 1  # a connection: each pipeline sent to a Valkey that never answers needs a new one
            held.append(writer)

        server = await asyncio.start_server(silent, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        client = Redis.from_url(f"redis://127.0.0.1:{port}/0", socket_connect_timeout=0.2, socket_timeout=0.2)
        try:
            cache = TenantCache(client)
            for _ in range(cache_module.TRIP_AFTER):  # each waits its 50 ms, then the breaker opens
                await cache.get(THING, tenant(), "k", load=Source({"v": 1}).load)
            await asyncio.sleep(0.05)
            tripped = connections
            started = time.monotonic()
            for _ in range(50):
                await cache.get(THING, tenant(), "k", load=Source({"v": 1}).load)
            skipped_in = time.monotonic() - started
            during = connections - tripped
            await asyncio.sleep(0.35)  # the breaker lets one pipeline probe
            await cache.get(THING, tenant(), "k", load=Source({"v": 1}).load)
            await asyncio.sleep(0.05)
            return tripped, during, connections - tripped - during, skipped_in
        finally:
            await client.aclose()
            for writer in held:
                writer.close()
            server.close()

    tripped, during, probes, skipped_in = asyncio.run(scenario())
    assert tripped == cache_module.TRIP_AFTER
    assert during == 0 and skipped_in < 0.05  # 50 requests, no Valkey call, no 50 ms wait each
    assert probes == 1


@pytest.mark.integration
def test_a_burst_on_a_busy_process_is_served_from_the_cache() -> None:
    """2,000 requests, whose own work after the cache answers keeps the event loop busy past the budget."""
    contexts = [tenant() for _ in range(2000)]

    async def scenario(cache: TenantCache, client: Redis) -> int:
        source = Source({"v": 1})

        async def request(number: int) -> None:
            await cache.get(THING, contexts[number], "k", load=source.load)
            if number % 100 == 0:
                time.sleep(2 * cache_module.TIMEOUT)  # noqa: ASYNC251 - blocks the loop on purpose

        await asyncio.gather(*(cache.get(THING, context, "k", load=source.load) for context in contexts))
        source.loads = 0
        await asyncio.gather(*(request(number) for number in range(len(contexts))))
        return source.loads

    assert run(scenario) <= 400  # a saturated machine can make a few of the pipelines late, never the whole burst
