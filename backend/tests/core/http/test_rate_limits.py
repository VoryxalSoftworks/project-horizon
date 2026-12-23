"""Rate limits (09-api-design §3.7): per-user and per-tenant token buckets in Valkey, 429 with Retry-After,
RateLimit-* headers on every response, and fail open when Valkey does not answer."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from http_support import as_caller, conventions_app
from httpx import ASGITransport, AsyncClient, Response
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from redis.asyncio import Redis

from horizon.core.http import rate_limits
from horizon.core.http.conventions import api_router
from horizon.core.http.identity import RequestIdentity
from horizon.core.http.rate_limits import RateLimiter, cost
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext


def app_with(limiter: RateLimiter | None) -> FastAPI:
    app = conventions_app()
    app.state.rate_limiter = limiter
    router = api_router()

    @router.get("/ping")
    async def ping() -> dict[str, str]:
        return {"pong": "yes"}

    @router.post("/exports", openapi_extra=cost(5))
    async def export() -> dict[str, str]:
        return {"export": "started"}

    app.include_router(router)
    return app


@asynccontextmanager
async def limited(user: int, tenant: int, url: str | None = None) -> AsyncIterator[AsyncClient]:
    cache_url = url or load_settings().cache_url.get_secret_value()  # type: ignore[union-attr]
    cache = Redis.from_url(cache_url, socket_connect_timeout=0.2, socket_timeout=0.2)
    try:
        limiter = RateLimiter(cache, user_per_minute=user, key_per_minute=2 * user, tenant_per_minute=tenant)
        if url is None:
            await limiter.warm_up()  # as the API does at start
        app = app_with(limiter)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            yield http
    finally:
        await cache.aclose()


def run_requests(user: int, tenant: int, calls: list[tuple[str, str, dict[str, str]]]) -> list[Response]:
    async def scenario() -> list[Response]:
        async with limited(user, tenant) as http:
            return [await http.request(method, path, headers=headers) for method, path, headers in calls]

    return asyncio.run(scenario())


@pytest.mark.integration
def test_the_user_bucket_runs_out_with_429_and_retry_after() -> None:
    me = as_caller(uuid.uuid4())
    responses = run_requests(3, 100, [("GET", "/v1/ping", me)] * 4)

    assert [r.status_code for r in responses] == [200, 200, 200, 429]
    assert [r.headers["ratelimit-remaining"] for r in responses] == ["2", "1", "0", "0"]
    assert all(r.headers["ratelimit-limit"] == "3" for r in responses)
    refused = responses[-1]
    assert refused.json()["code"] == "rate_limited"
    assert refused.headers["content-type"] == "application/problem+json"
    assert 1 <= int(refused.headers["retry-after"]) <= 20  # one token in 20 s at 3 a minute


@pytest.mark.integration
def test_the_tenant_bucket_is_shared_by_its_users() -> None:
    tenant = uuid.uuid4()
    calls = [("GET", "/v1/ping", as_caller(tenant, user=f"user-{n}")) for n in range(4)]
    calls.append(("GET", "/v1/ping", as_caller(uuid.uuid4())))  # another tenant is not affected

    responses = run_requests(100, 3, calls)

    assert [r.status_code for r in responses] == [200, 200, 200, 429, 200]


@pytest.mark.integration
def test_a_key_has_a_bucket_of_its_own_and_shares_the_tenants() -> None:
    tenant = TenantContext(uuid.uuid4())
    user = RequestIdentity(tenant, "user-1")
    keys = [RequestIdentity(tenant, str(uuid.uuid4()), key_permissions=frozenset()) for _ in range(2)]

    async def scenario() -> list[bool]:
        cache = Redis.from_url(load_settings().cache_url.get_secret_value())  # type: ignore[union-attr]
        try:
            limiter = RateLimiter(cache, user_per_minute=1, key_per_minute=2, tenant_per_minute=4)
            await limiter.warm_up()
            callers = [keys[0], keys[0], keys[0], user, user, keys[1], keys[1]]
            return [d is not None and d.allowed for d in [await limiter.check(caller) for caller in callers]]
        finally:
            await cache.aclose()

    # The first key's two, the user's one, and one of the second key's two: the tenant's four are then spent.
    assert asyncio.run(scenario()) == [True, True, False, True, False, True, False]


@pytest.mark.integration
def test_a_route_can_cost_more() -> None:
    me = as_caller(uuid.uuid4())
    responses = run_requests(10, 100, [("POST", "/v1/exports", me)] * 3)

    assert [r.status_code for r in responses] == [200, 200, 429]
    assert responses[1].headers["ratelimit-remaining"] == "0"


@pytest.mark.integration
def test_a_refused_request_spends_nothing() -> None:
    me = as_caller(uuid.uuid4())
    # 6 tokens: the export (5) runs, the next export is refused, and the 1 token left still serves a ping.
    responses = run_requests(
        6, 100, [("POST", "/v1/exports", me), ("POST", "/v1/exports", me), ("GET", "/v1/ping", me)]
    )

    assert [r.status_code for r in responses] == [200, 429, 200]


@pytest.mark.integration
def test_concurrent_requests_never_overspend() -> None:
    identity = RequestIdentity(TenantContext(uuid.uuid4()), "user-1")

    async def scenario() -> int:
        cache = Redis.from_url(load_settings().cache_url.get_secret_value())  # type: ignore[union-attr]
        try:
            limiter = RateLimiter(cache, user_per_minute=50, key_per_minute=2 * 50, tenant_per_minute=1_000)
            await limiter.warm_up()
            decisions = await asyncio.gather(*(limiter.check(identity) for _ in range(200)))
            return sum(1 for d in decisions if d is not None and d.allowed)
        finally:
            await cache.aclose()

    assert asyncio.run(scenario()) == 50


def test_an_unreachable_cache_lets_requests_through(
    caplog: pytest.LogCaptureFixture, spans: InMemorySpanExporter
) -> None:
    me = as_caller(uuid.uuid4())

    async def scenario() -> list[Response]:
        async with limited(1, 1, url="redis://127.0.0.1:9/0") as http:  # nothing listens on port 9
            return [await http.get("/v1/ping", headers=me) for _ in range(3)]

    with caplog.at_level(logging.WARNING, logger="horizon.http.rate_limits"):
        responses = asyncio.run(scenario())

    assert [r.status_code for r in responses] == [200, 200, 200]
    assert all("ratelimit-limit" not in r.headers for r in responses)
    assert len([r for r in caplog.records if "rate limits skipped" in r.message]) == 1  # not once per request


def test_without_a_limiter_nothing_is_limited() -> None:
    async def scenario() -> Response:
        async with AsyncClient(transport=ASGITransport(app=app_with(None)), base_url="http://test") as http:
            return await http.get("/v1/ping", headers=as_caller(uuid.uuid4()))

    response = asyncio.run(scenario())
    assert response.status_code == 200 and "ratelimit-limit" not in response.headers


def test_a_route_costs_at_least_one_token() -> None:
    with pytest.raises(ValueError):
        cost(0)


@pytest.mark.integration
def test_a_cache_that_forgot_the_script_is_taught_it_again() -> None:
    identity = RequestIdentity(TenantContext(uuid.uuid4()), "user-1")

    async def scenario() -> list[bool]:
        cache = Redis.from_url(load_settings().cache_url.get_secret_value())  # type: ignore[union-attr]
        try:
            limiter = RateLimiter(cache, user_per_minute=10, key_per_minute=2 * 10, tenant_per_minute=100)
            await limiter.warm_up()
            first = await limiter.check(identity)
            await cache.script_flush()  # as after a restart or a failover
            second = await limiter.check(identity)
            return [
                first is not None and first.allowed,
                second is not None and second.allowed,
                second is not None and second.buckets[0].left == 8,
            ]
        finally:
            await cache.aclose()

    assert asyncio.run(scenario()) == [True, True, True]  # the resent check spent once, not twice


def test_a_cache_that_hangs_fails_open_quickly() -> None:
    # A server that accepts connections and never answers: the hard case, unlike a refused connection.
    identity = RequestIdentity(TenantContext(uuid.uuid4()), "user-1")

    async def scenario() -> tuple[list[object], float]:
        held: list[asyncio.StreamWriter] = []

        async def silent(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            held.append(writer)

        server = await asyncio.start_server(silent, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        cache = Redis.from_url(f"redis://127.0.0.1:{port}/0", socket_connect_timeout=0.2, socket_timeout=0.2)
        try:
            limiter = RateLimiter(cache, user_per_minute=10, key_per_minute=2 * 10, tenant_per_minute=100)
            started = asyncio.get_running_loop().time()
            decisions = await asyncio.gather(*(limiter.check(identity) for _ in range(20)))
            return list(decisions), asyncio.get_running_loop().time() - started
        finally:
            await cache.aclose()
            for writer in held:
                writer.close()
            server.close()

    decisions, elapsed = asyncio.run(scenario())
    assert decisions == [None] * 20
    assert elapsed < 0.5  # the pipeline's 100 ms, not the socket timeouts of 20 requests


@pytest.mark.integration
def test_a_refusal_reports_the_bucket_that_refused() -> None:
    me = as_caller(uuid.uuid4())
    # The user bucket (100) has room; the tenant bucket (6) cannot pay the export's 5 twice.
    responses = run_requests(100, 6, [("POST", "/v1/exports", me), ("POST", "/v1/exports", me)])

    refused = responses[1]
    assert refused.status_code == 429
    assert (refused.headers["ratelimit-limit"], refused.headers["ratelimit-remaining"]) == ("6", "1")


@pytest.mark.integration
def test_a_route_that_costs_more_than_a_bucket_is_a_fault() -> None:
    me = as_caller(uuid.uuid4())
    response = run_requests(3, 100, [("POST", "/v1/exports", me)])[0]  # costs 5, the user bucket holds 3

    assert (response.status_code, response.json()["code"]) == (500, "internal_error")


@pytest.mark.integration
def test_keys_carry_the_tenant_prefix_of_the_cache() -> None:
    tenant = uuid.uuid4()
    run_requests(10, 100, [("GET", "/v1/ping", as_caller(tenant))])

    async def found() -> int:
        cache = Redis.from_url(load_settings().cache_url.get_secret_value())  # type: ignore[union-attr]
        try:
            return int(await cache.exists(f"t:{{{tenant}}}:rl:t", f"t:{{{tenant}}}:rl:u:user-1"))
        finally:
            await cache.aclose()

    assert asyncio.run(found()) == 2


@pytest.mark.integration
def test_a_burst_on_a_busy_process_is_checked() -> None:
    """2,000 requests, whose own work after the check keeps the event loop busy past the budget: they
    are still checked."""

    async def scenario() -> int:
        cache = Redis.from_url(load_settings().cache_url.get_secret_value())  # type: ignore[union-attr]
        try:
            limiter = RateLimiter(cache, user_per_minute=10, key_per_minute=2 * 10, tenant_per_minute=100)
            await limiter.warm_up()

            async def request(number: int) -> bool:
                decision = await limiter.check(RequestIdentity(TenantContext(uuid.uuid4()), "user-1"))
                if number % 200 == 0:
                    time.sleep(2 * rate_limits.TIMEOUT)  # noqa: ASYNC251 - blocks the loop on purpose
                return decision is None

            return sum(await asyncio.gather(*(request(number) for number in range(2000))))
        finally:
            await cache.aclose()

    assert asyncio.run(scenario()) <= 400  # a saturated machine can make a few pipelines late, never all of them
