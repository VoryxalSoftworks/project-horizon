"""Backpressure and per-agent request limits of one gateway process (issue #103)."""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from fastapi import FastAPI

from horizon.core.http.errors import RateLimited
from horizon_gateway.limits import Admission, AgentRequests


def test_an_agent_gets_its_requests_a_minute_then_429_until_they_refill() -> None:
    now = [0.0]
    limits = AgentRequests(2, clock=lambda: now[0])
    agent, other = uuid.uuid4(), uuid.uuid4()

    limits.spend(agent)
    limits.spend(agent)
    with pytest.raises(RateLimited) as refused:
        limits.spend(agent)
    limits.spend(other)  # each agent has its own
    now[0] = 30.0  # one token back after half a minute at 2 a minute
    limits.spend(agent)

    assert refused.value.retry_after == 30


def test_a_full_gateway_answers_503_with_retry_after_before_any_work() -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []
    inner = FastAPI()

    @inner.get("/agent/v1/slow")
    async def slow() -> dict[str, str]:
        calls.append("slow")
        entered.set()
        await release.wait()
        return {}

    @inner.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        app = Admission(inner, limit=1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client:
            first = asyncio.create_task(client.get("/agent/v1/slow"))
            await entered.wait()
            busy = await client.get("/agent/v1/slow")
            probe = await client.get("/healthz")
            release.set()
            return await first, busy, probe

    first, busy, probe = asyncio.run(scenario())

    assert (first.status_code, probe.status_code) == (200, 200)  # probes are never turned away
    assert busy.status_code == 503 and busy.headers["Retry-After"] == "5"
    assert busy.json()["code"] == "gateway_overloaded"
    assert calls == ["slow"]  # the refused request did nothing
