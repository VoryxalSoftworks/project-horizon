"""An agent's upload in parts (issue #328), at the real gateway with the local stack's MinIO: a broken transfer goes on
from the last part, and what is never finished leaves nothing. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import http.client
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any

import httpx
import pytest
from agent_certs import TestCA
from cryptography import x509
from sqlalchemy import text
from test_ingestion import new_tenant, runtime
from test_ingestion_gateway import Gateway, agent_ca, ask_upload, enrolled, until, with_gateway

from horizon.core.db_roles import ADMIN
from horizon.core.tenancy import TenantContext
from horizon.modules.ingestion.domain.uploads import PART_SIZE

__all__ = ["agent_ca"]  # a fixture
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ROW = b"SKU1,2026-01-05,10.00\n"
FILE = b"sku,week,qty\n" + ROW * ((PART_SIZE + 1_000_000) // len(ROW))  # a whole part and a short one


def put_part(url: str, body: bytes, headers: Mapping[str, str]) -> tuple[int, str]:
    request = urllib.request.Request(url, data=body, method="PUT", headers=dict(headers))  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - the local stack's endpoint
            return int(response.status), str(response.headers["ETag"])
    except urllib.error.HTTPError as exc:
        return exc.code, ""


def refusal(url: str, size: int, headers: Mapping[str, str]) -> int:
    """What the store answers before it takes any bytes. It closes the connection when it refuses, and `urllib`, which
    reads the answer only after it sent the whole body, can then see a broken pipe instead."""
    target = httpx.URL(url)
    connection = http.client.HTTPConnection(target.host, target.port, timeout=30)
    try:
        announced = {**headers, "Content-Length": str(size), "Expect": "100-continue"}
        connection.request("PUT", target.raw_path.decode(), headers=announced)
        return connection.getresponse().status
    finally:
        connection.close()


class Parts:
    """One agent's upload in parts, step by step."""

    def __init__(self, gateway: Gateway, certificate: x509.Certificate, body: bytes = FILE) -> None:
        self.gateway, self.headers, self.body = gateway, gateway.as_agent(certificate), body
        self.id = ""

    async def post(self, path: str, body: object = None) -> httpx.Response:
        return await self.gateway.http.post(f"/agent/v1/uploads{path}", json=body, headers=self.headers)

    async def ask(self) -> httpx.Response:
        body = {"filename": "sd2.csv", "content_type": "text/csv", "size": len(self.body), "in_parts": True}
        answer = await self.post("", body)
        if answer.status_code == 201:
            self.id = answer.json()["upload_id"]
        return answer

    async def url(self, number: int) -> httpx.Response:
        return await self.post(f"/{self.id}/parts/{number}")

    async def send(self, number: int) -> str:
        ticket = await self.url(number)
        assert ticket.status_code == 201, ticket.text
        piece = self.body[(number - 1) * PART_SIZE : number * PART_SIZE]
        status, etag = await asyncio.to_thread(put_part, ticket.json()["url"], piece, ticket.json()["headers"])
        assert status == 200 and etag
        return etag

    async def complete(self, etags: list[str] | None) -> httpx.Response:
        return await self.post(f"/{self.id}:complete", None if etags is None else {"etags": etags})

    async def inspected(self) -> dict[str, Any]:
        async def read() -> dict[str, Any]:
            path = f"/agent/v1/uploads/{self.id}"
            return (await self.gateway.http.get(path, headers=self.headers)).json()  # type: ignore[no-any-return]

        return await until(read, lambda upload: upload["status"] != "awaiting_file")


async def unfinished(context: TenantContext) -> int:
    """How many unfinished uploads the store holds for the tenant. MinIO lists them by their whole key only."""
    async with runtime(ADMIN) as (admin, storage):
        async with admin.engine.connect() as conn:
            query = text("SELECT object_key FROM ingestion.uploads WHERE tenant_id = :t")
            keys = (await conn.execute(query, {"t": context.tenant_id})).scalars().all()
        return sum([await storage.lingers(key) and not await storage.exists(key) for key in keys])


async def change(context: TenantContext, assignment: str) -> None:
    async with runtime(ADMIN) as (admin, _), admin.engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE ingestion.uploads SET {assignment} WHERE tenant_id = :t"),  # noqa: S608 - the test's own
            {"t": context.tenant_id},
        )


def test_a_file_in_parts_is_resumed_and_joined_once(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme = await new_tenant(tenants, "acme")
        parts = Parts(gateway, await enrolled(agent_ca, acme))
        ticket = await parts.ask()
        assert ticket.json()["part_size"] == PART_SIZE and "url" not in ticket.json()
        first = await parts.send(1)
        await change(acme, "url_expires_at = now() - interval '1 hour', created_at = now() - interval '1 day'")
        lost = await parts.send(2)  # its answer did not arrive: the agent sends the part again
        second = await parts.send(2)
        assert lost == second

        for wrong in (None, [first], ['"0"', second]):
            refused = await parts.complete(wrong)
            assert (refused.status_code, refused.json()["code"]) == (422, "invalid_parts"), wrong
        assert (await parts.complete([first, second])).status_code == 202
        assert (await parts.complete([first, second])).status_code == 202  # the first answer was lost
        upload = await parts.inspected()
        assert (upload["status"], upload["size"]) == ("inspected", len(FILE))
        assert await unfinished(acme) == 0

        late = await parts.url(1)
        assert (late.status_code, late.json()["code"]) == (409, "upload_not_ready")

    with_gateway(agent_ca, scenario)


def test_a_part_has_its_exact_size_and_number(migrated: str, tenants: list[TenantContext], agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        agent = await enrolled(agent_ca, acme)
        parts = Parts(gateway, agent)
        await parts.ask()
        ticket = (await parts.url(2)).json()
        status, _ = await asyncio.to_thread(put_part, ticket["url"], b"x" * 10, {})
        assert status == 403
        assert [(await parts.url(number)).status_code for number in (0, 3)] == [422, 422]

        other = Parts(gateway, await enrolled(agent_ca, globex))
        other.id = parts.id
        answers = [await other.url(1), await other.complete(["x"]), await other.post(f"/{parts.id}:abort")]
        assert [(a.status_code, a.json()["code"]) for a in answers] == [(404, "upload_not_found")] * 3

        whole = Parts(gateway, agent)
        whole.id = (await ask_upload(gateway, agent, 10)).json()["upload_id"]
        assert [(await whole.url(1)).status_code, (await whole.complete(["x"])).status_code] == [422, 422]

    with_gateway(agent_ca, scenario)


def test_an_upload_that_is_given_up_leaves_no_parts(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme = await new_tenant(tenants, "acme")
        parts = Parts(gateway, await enrolled(agent_ca, acme))
        await parts.ask()
        racing = await asyncio.gather(parts.url(1), parts.url(1))  # both would start the multipart upload: one does
        ids = {httpx.URL(answer.json()["url"]).params["uploadId"] for answer in racing}
        assert len(ids) == 1
        ticket = racing[0].json()
        assert (await asyncio.to_thread(put_part, ticket["url"], FILE[:PART_SIZE], ticket["headers"]))[0] == 200
        assert await unfinished(acme) == 1

        for _ in range(2):  # safe to repeat
            assert (await parts.post(f"/{parts.id}:abort")).status_code == 204
        assert await unfinished(acme) == 0
        assert await asyncio.to_thread(refusal, ticket["url"], PART_SIZE, ticket["headers"]) == 404

    with_gateway(agent_ca, scenario)


def test_an_upload_in_parts_is_open_while_its_last_url_works_and_ends_after_three_days(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme = await new_tenant(tenants, "acme")
        agent = await enrolled(agent_ca, acme)
        parts = Parts(gateway, agent)
        await parts.ask()
        await change(acme, "created_at = now() - interval '1 hour'")
        assert (await parts.url(1)).status_code == 201
        busy = await ask_upload(gateway, agent, 10)
        assert (busy.status_code, busy.json()["code"]) == (429, "quota_exceeded")
        assert (await parts.url(2)).status_code == 201  # it is the open one
        await parts.post(f"/{parts.id}:abort")
        assert (await ask_upload(gateway, agent, 10)).status_code == 201

        resumed = await parts.url(1)  # left, and another took its place
        assert (resumed.status_code, resumed.json()["code"]) == (429, "quota_exceeded")

        await change(acme, "created_at = now() - interval '73 hours'")
        old = await parts.url(1)
        assert (old.status_code, old.json()["code"]) == (409, "upload_expired")

    with_gateway(agent_ca, scenario, gateway_open_uploads=1)


def test_the_gateway_changes_nothing_of_an_upload_but_its_parts(migrated: str, connect: Any) -> None:  # noqa: ANN401
    async def scenario() -> dict[str, bool]:
        admin = await connect(ADMIN, migrated)
        try:
            query = "SELECT has_column_privilege('ingest_rt', 'ingestion.uploads', $1, 'UPDATE')"
            columns = ("multipart_id", "url_expires_at", "part_size", "status", "size", "object_key")
            return {column: await admin.fetchval(query, column) for column in columns}
        finally:
            await admin.close()

    granted = asyncio.run(scenario())

    assert [column for column, allowed in granted.items() if allowed] == ["multipart_id", "url_expires_at"]
