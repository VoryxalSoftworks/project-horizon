"""A tenant lists its Bridge Agents and revokes one (issue #329), on a migrated throwaway database, through the real
API and the real gateway. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from agent_certs import TestCA, fingerprint, signing_request
from cryptography import x509
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from test_agent_enrolment import (
    ADMIN_ROLE,
    TENANT_ADMIN,
    actions,
    created,
    enrol,
    enrolled,
    heartbeat,
    record,
    rotated,
    signing,
)
from test_ingestion import SD2_MAPPING, http_put, new_tenant, runtime
from test_ingestion_gateway import Gateway, ask_upload, sent
from test_upload_routes import VIEWER, Api, HeaderIdentity, until

from horizon.core.db_roles import ADMIN, API, INGEST, RUNTIME_ROLES
from horizon.core.permissions import ROLES
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app
from horizon.modules.ingestion import api as ingestion
from horizon_gateway.routes import router as gateway_routes

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

SHOWN = {"id", "name", "status", "version", "last_seen_at", "certificate_expires_at"}
REVOKE = text("SELECT ingestion.revoke_agent(:id)")
Tenants = list[TenantContext]


@pytest.fixture(scope="module")
def agent_ca() -> TestCA:
    return TestCA.new()


@asynccontextmanager
async def the_api() -> AsyncIterator[Api]:
    app = create_app(load_settings())
    app.add_middleware(HeaderIdentity)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
    ):
        yield Api(http, app)


def with_both(ca: TestCA, scenario: Callable[[Gateway, Api], Awaitable[None]]) -> None:
    """The gateway, which signs with the test CA, and the API, over one database."""

    async def both(gateway: Gateway) -> None:
        async with the_api() as api:
            await scenario(gateway, api)

    signing(ca, both)


async def revoke(api: Api, context: TenantContext, agent_id: uuid.UUID) -> dict[str, Any]:
    answer = await api.http.post(f"/v1/agents/{agent_id}:revoke", headers=api.caller(context, ADMIN_ROLE))
    assert answer.status_code == 200, answer.text
    return answer.json()  # type: ignore[no-any-return]


async def listed(api: Api, context: TenantContext, role: str = VIEWER[0], **page: Any) -> dict[str, Any]:  # noqa: ANN401
    answer = await api.http.get("/v1/agents", params=page, headers=api.caller(context, (role,)))
    assert answer.status_code == 200, answer.text
    return answer.json()  # type: ignore[no-any-return]


def refused(answer: httpx.Response) -> bool:
    return answer.status_code == 401 and answer.json()["code"] == "agent_refused"


# ---- the list --------------------------------------------------------------------------------------------- #


def test_every_role_lists_the_tenants_agents(migrated: str, tenants: Tenants, agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        retired, _ = await enrolled(gateway, acme)
        await revoke(api, acme, retired.agent.id)
        active, certificate = await enrolled(gateway, acme)
        beat = await gateway.http.post(
            "/agent/v1/heartbeat", json={"version": "1.2.3"}, headers=gateway.as_agent(certificate)
        )
        assert beat.status_code == 204
        pending = await created(acme, "plant 2")
        await created(other)

        page = await listed(api, acme)

        assert [(one["id"], one["name"], one["status"]) for one in page["items"]] == [  # the newest first
            (str(pending.agent.id), "plant 2", "pending"),
            (str(active.agent.id), "plant 1", "active"),
            (str(retired.agent.id), "plant 1", "revoked"),
        ]
        assert page["next_cursor"] is None
        assert all(set(one) == SHOWN for one in page["items"])
        waiting, working, _ = page["items"]
        assert (waiting["version"], waiting["last_seen_at"], waiting["certificate_expires_at"]) == (None, None, None)
        assert working["version"] == "1.2.3" and working["last_seen_at"] is not None
        ends = certificate.not_valid_after_utc
        assert working["certificate_expires_at"] == ends.isoformat().replace("+00:00", "Z")
        for role in ROLES:
            assert await listed(api, acme, role) == page, role
        nobody = await api.http.get("/v1/agents", headers=api.caller(acme, ()))
        assert nobody.status_code == 403

    with_both(agent_ca, scenario)


def test_the_list_is_read_by_pages(migrated: str, tenants: Tenants) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        made = [str((await created(acme, f"plant {n}")).agent.id) for n in range(5)]
        async with the_api() as api:
            found, cursor, sizes = [], None, []
            while True:
                page = await listed(api, acme, limit=2, **({} if cursor is None else {"cursor": cursor}))
                found += [one["id"] for one in page["items"]]
                sizes.append(len(page["items"]))
                if (cursor := page["next_cursor"]) is None:
                    break
        assert (found, sizes) == (made[::-1], [2, 2, 1])

    asyncio.run(scenario())


# ---- what a revocation ends ------------------------------------------------------------------------------- #


def test_a_revoked_agent_is_refused_from_the_next_request(migrated: str, tenants: Tenants, agent_ca: TestCA) -> None:
    """Its current certificate and the next one that a rotation signed, on every route of the gateway."""
    calls = [
        (method, re.sub(r"\{(\w+)\}", lambda name: "1" if name[1] == "number" else str(uuid.uuid4()), route.path))
        for route in gateway_routes.routes
        for method in route.methods  # type: ignore[attr-defined]
        if route.path != "/agent/v1/enrol"  # type: ignore[attr-defined]
    ]
    assert len(calls) == 10

    async def ask(gateway: Gateway, certificate: x509.Certificate) -> list[httpx.Response]:
        headers = gateway.as_agent(certificate)
        return [
            await gateway.http.request(method, path, headers=headers, json=None if method == "GET" else {})
            for method, path in calls
        ]

    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        new, current = await enrolled(gateway, acme)
        following = await rotated(gateway, current)  # signed, and not used yet
        kept, neighbour = await enrolled(gateway, acme)
        assert not any(refused(answer) for answer in await ask(gateway, current))  # each route knows the agent

        answer = await revoke(api, acme, new.agent.id)

        assert (answer["id"], answer["status"], set(answer)) == (str(new.agent.id), "revoked", SHOWN)
        for certificate in (current, following):
            assert all(refused(answer) for answer in await ask(gateway, certificate))
        stored = await record(acme, new.agent.id)
        assert (stored["status"], stored["next_certificate_sha256"]) == ("revoked", None)
        assert stored["revoked_at"] is not None and stored["certificate_sha256"] == fingerprint(current)
        assert await heartbeat(gateway, neighbour) == 204  # the tenant's other agent works on
        assert (await record(acme, kept.agent.id))["status"] == "active"

    with_both(agent_ca, scenario)


def test_a_revoked_agents_code_enrols_nothing(migrated: str, tenants: Tenants, agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        new = await created(acme)

        assert (await revoke(api, acme, new.agent.id))["status"] == "revoked"

        assert refused(await enrol(gateway, str(new.code)))
        stored = await record(acme, new.agent.id)
        assert (stored["enrolment_code_sha256"], stored["enrolment_expires_at"]) == (None, None)

    with_both(agent_ca, scenario)


def test_an_upload_under_way_is_not_ingested_by_a_revoked_agent(
    migrated: str, tenants: Tenants, agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        new, certificate = await enrolled(gateway, acme)
        ticket = (await ask_upload(gateway, certificate, 10)).json()
        await revoke(api, acme, new.agent.id)

        # The lake takes the file its URL was signed for. Nothing reads it: the agent cannot say it is there.
        assert await asyncio.to_thread(http_put, ticket["url"], b"a,b\n1,2\n3\n", ticket["headers"]) == 200
        headers, path = gateway.as_agent(certificate), f"/agent/v1/uploads/{ticket['upload_id']}"
        assert refused(await gateway.http.post(f"{path}:complete", headers=headers))
        assert refused(await gateway.http.post(f"{path}:ingest", json={"dataset": "items"}, headers=headers))
        assert refused(await ask_upload(gateway, certificate, 10))
        upload = await api.http.get(f"/v1/uploads/{ticket['upload_id']}", headers=api.caller(acme))
        assert (upload.json()["status"], upload.json()["batch"]) == ("awaiting_file", None)

    with_both(agent_ca, scenario)


def test_a_batch_accepted_before_the_revocation_finishes(
    migrated: str, sd2: bytes, tenants: Tenants, agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        new, certificate = await enrolled(gateway, acme)
        upload = await sent(gateway, certificate, sd2)
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, uuid.UUID(upload["id"]), SD2_MAPPING, actor=TENANT_ADMIN)
        headers = gateway.as_agent(certificate)
        accepted = await gateway.http.post(
            f"/agent/v1/uploads/{upload['id']}:ingest", json={"dataset": "demand_history"}, headers=headers
        )
        assert accepted.status_code == 202, accepted.text
        await revoke(api, acme, new.agent.id)

        assert refused(await gateway.http.get(f"/agent/v1/batches/{accepted.json()['id']}", headers=headers))

        async def read() -> dict[str, Any]:
            found = await api.http.get(f"/v1/batches/{accepted.json()['id']}", headers=api.caller(acme))
            return found.json()  # type: ignore[no-any-return]

        batch = await until(read, lambda one: one["status"] not in ("staging", "staged", "validated"))
        assert (batch["status"], batch["rows"]) == ("committed", sd2.count(b"\n") - 1)

    with_both(agent_ca, scenario)


# ---- at the same moment ----------------------------------------------------------------------------------- #


async def waits(task: asyncio.Task[Any]) -> None:
    """Returns once a statement of the test's database waits for a lock, which only the task's can."""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with runtime(ADMIN) as (work, _), asyncio.timeout(20):
        while True:
            async with work.engine.connect() as conn:
                if (await conn.execute(waiting)).scalar_one():
                    break
            assert not task.done(), "it did not wait for the row"
            await asyncio.sleep(0.05)
    assert not task.done()


@asynccontextmanager
async def revoking(context: TenantContext, agent_id: uuid.UUID) -> AsyncIterator[AsyncConnection]:
    """A revocation that is committed when the block ends."""
    async with runtime(API) as (work, _), work.transaction(context) as conn:
        assert (await conn.execute(REVOKE, {"id": agent_id})).scalar_one() is True
        yield conn


def test_a_revocation_and_an_enrolment_at_once_leave_it_revoked(
    migrated: str, tenants: Tenants, agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        first, second = await created(acme), await created(acme)

        # The enrolment holds the row: the revocation waits, then ends the certificate it made.
        certificate = agent_ca.issue(acme.tenant_id, first.agent.id)
        signs, commits = asyncio.Event(), asyncio.Event()
        async with runtime(INGEST) as (work, _):

            async def enrolling() -> None:
                async with work.transaction(acme) as conn:
                    await conn.execute(
                        text(
                            "UPDATE ingestion.agents SET status = 'active', certificate_sha256 = :sha, "
                            "certificate_expires_at = :ends, enrolment_code_sha256 = NULL, "
                            "enrolment_expires_at = NULL WHERE id = :id"
                        ),
                        {
                            "sha": fingerprint(certificate),
                            "ends": certificate.not_valid_after_utc,
                            "id": first.agent.id,
                        },
                    )
                    signs.set()
                    await commits.wait()

            enrolment = asyncio.create_task(enrolling())
            await signs.wait()
            revocation = asyncio.create_task(revoke(api, acme, first.agent.id))
            await waits(revocation)
            commits.set()
            await enrolment
            assert (await revocation)["status"] == "revoked"
        assert await heartbeat(gateway, certificate) == 401
        assert (await record(acme, first.agent.id))["status"] == "revoked"

        # The revocation holds the row: the enrolment waits, then finds nothing.
        async with revoking(acme, second.agent.id):
            late = asyncio.create_task(enrol(gateway, str(second.code)))
            await waits(late)
        assert refused(await late)
        stored = await record(acme, second.agent.id)
        assert (stored["status"], stored["certificate_sha256"]) == ("revoked", None)

    with_both(agent_ca, scenario)


def test_a_revocation_and_a_rotation_at_once_leave_it_revoked(
    migrated: str, tenants: Tenants, agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        first, current = await enrolled(gateway, acme)
        second, other = await enrolled(gateway, acme)
        third, before = await enrolled(gateway, acme)
        unused = await rotated(gateway, before)

        # The rotation holds the row: the revocation waits, then clears the certificate it signed.
        following = agent_ca.issue(acme.tenant_id, first.agent.id)
        async with runtime(INGEST) as (work, _):
            async with work.transaction(acme) as conn:
                await conn.execute(
                    text(
                        "UPDATE ingestion.agents SET next_certificate_sha256 = :sha, "
                        "next_certificate_expires_at = :ends WHERE id = :id"
                    ),
                    {"sha": fingerprint(following), "ends": following.not_valid_after_utc, "id": first.agent.id},
                )
                revocation = asyncio.create_task(revoke(api, acme, first.agent.id))
                await waits(revocation)
            assert (await revocation)["status"] == "revoked"
        assert [await heartbeat(gateway, one) for one in (current, following)] == [401, 401]

        # The revocation holds the row: a rotation that passed the check before it waits, then signs nothing.
        async with revoking(acme, second.agent.id):
            rotation = asyncio.create_task(
                gateway.http.post(
                    "/agent/v1/certificate", json={"csr": signing_request()[1]}, headers=gateway.as_agent(other)
                )
            )
            await waits(rotation)
        assert refused(await rotation)

        # And the first use of a next certificate is refused and makes nothing current.
        async with revoking(acme, third.agent.id):
            first_use = asyncio.create_task(heartbeat(gateway, unused))
            await waits(first_use)
        assert await first_use == 401
        for agent in (first, second, third):
            stored = await record(acme, agent.agent.id)
            assert (stored["status"], stored["next_certificate_sha256"]) == ("revoked", None)
        assert "agent.certificate_rotated" not in await actions(acme, third.agent.id)

    with_both(agent_ca, scenario)


# ---- who may, and what is recorded ------------------------------------------------------------------------ #


def test_only_a_tenant_admin_revokes(migrated: str, tenants: Tenants) -> None:
    async def scenario() -> None:
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        new = await created(acme)
        path = f"/v1/agents/{new.agent.id}:revoke"
        async with the_api() as api:
            for role in ROLES - {ADMIN_ROLE[0]}:
                assert (await api.http.post(path, headers=api.caller(acme, (role,)))).status_code == 403, role
            elsewhere = await api.http.post(path, headers=api.caller(other, ADMIN_ROLE))
            unknown = await api.http.post(f"/v1/agents/{uuid.uuid4()}:revoke", headers=api.caller(acme, ADMIN_ROLE))
        for answer in (elsewhere, unknown):
            assert (answer.status_code, answer.json()["code"]) == (404, "agent_not_found")
        assert (await record(acme, new.agent.id))["status"] == "pending"
        assert await actions(acme, new.agent.id) == ["agent.created"]
        assert await actions(other, new.agent.id) == []

    asyncio.run(scenario())


def test_revoking_twice_records_one_event(migrated: str, tenants: Tenants) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        new = await created(acme)
        async with the_api() as api:
            answers = await asyncio.gather(*(revoke(api, acme, new.agent.id) for _ in range(3)))
            stored = await record(acme, new.agent.id)
            again = await revoke(api, acme, new.agent.id)
            events = await api.http.get(
                "/v1/audit-events", params={"target_id": str(new.agent.id)}, headers=api.caller(acme, ADMIN_ROLE)
            )
        assert all(answer == again for answer in answers)
        assert await record(acme, new.agent.id) == stored  # the time of the first one stays
        [revoked] = [event for event in events.json()["items"] if event["action"] == "agent.revoked"]
        assert (revoked["actor_type"], revoked["actor_id"]) == ("user", "user-1")
        assert await actions(acme, new.agent.id) == ["agent.created", "agent.revoked"]

    asyncio.run(scenario())


# ---- the API's role --------------------------------------------------------------------------------------- #


def test_the_api_role_reads_only_the_lists_columns(migrated: str, tenants: Tenants) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        new = await created(acme)
        columns = set(await record(acme, new.agent.id))
        assert columns > SHOWN and {"certificate_sha256", "next_certificate_sha256", "enrolment_code_sha256"} < columns
        async with runtime(API) as (work, _):
            async with work.transaction(acme) as conn:
                row = await conn.execute(text(f"SELECT {', '.join(sorted(SHOWN))} FROM ingestion.agents"))  # noqa: S608
                assert row.mappings().one()["id"] == new.agent.id
            for statement in (
                *(f"SELECT {column} FROM ingestion.agents" for column in sorted(columns - SHOWN)),  # noqa: S608
                "SELECT * FROM ingestion.agents",
                "SELECT id FROM ingestion.agents WHERE enrolment_code_sha256 IS NOT NULL",
                *(f"UPDATE ingestion.agents SET {column} = {column}" for column in sorted(columns)),  # noqa: S608
                "DELETE FROM ingestion.agents",
            ):
                with pytest.raises(DBAPIError, match="permission denied"):
                    async with work.transaction(acme) as conn:
                        await conn.execute(text(statement))

    asyncio.run(scenario())


def test_only_the_api_role_executes_the_revocation(migrated: str, tenants: Tenants) -> None:
    async def scenario() -> None:
        async with runtime(API) as (work, _), work.engine.connect() as conn:
            found = await conn.execute(
                text(
                    "SELECT r.rolname FROM pg_roles r, pg_proc p "
                    "WHERE p.oid = 'ingestion.revoke_agent(uuid)'::regprocedure AND r.rolname = ANY(:roles) "
                    "AND has_function_privilege(r.oid, p.oid, 'EXECUTE')"
                ),
                {"roles": list(RUNTIME_ROLES)},
            )
            assert list(found.scalars()) == [API]
            shape = await conn.execute(
                text(
                    "SELECT has_function_privilege('public', oid, 'EXECUTE'), prosecdef, proconfig "
                    "FROM pg_proc WHERE oid = 'ingestion.revoke_agent(uuid)'::regprocedure"
                )
            )
            assert tuple(shape.one()) == (False, True, ["search_path=pg_catalog, pg_temp"])

    asyncio.run(scenario())


def test_the_revocation_needs_a_bound_tenant(migrated: str, tenants: Tenants) -> None:
    async def scenario() -> None:
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        new = await created(acme)
        async with runtime(API) as (work, _):
            with pytest.raises(DBAPIError, match="no tenant is bound"):
                async with work.engine.connect() as conn:
                    await conn.execute(REVOKE, {"id": new.agent.id})
            async with work.transaction(other) as conn:
                assert (await conn.execute(REVOKE, {"id": new.agent.id})).scalar_one() is None
        assert (await record(acme, new.agent.id))["status"] == "pending"

    asyncio.run(scenario())
