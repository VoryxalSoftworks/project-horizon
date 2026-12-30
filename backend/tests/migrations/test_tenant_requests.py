"""Creating a tenant from the admin console (issue #550, ADR-0031): the console records a request and the provisioner
carries it out. On a migrated throwaway database, each side with its own database role."""

from __future__ import annotations

import asyncio
import sys
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import asyncpg
import console_tenant
import httpx
import pytest
from console_support import ADMIN_ID, console, make_tenant, work_as
from organizations_support import InMemoryOrganizations, no_key

from horizon.core.clickhouse import ClickHouse, TenantIdentities, admin_credentials, ensure_service_users
from horizon.core.db_roles import ADMIN, API, CONSOLE, PROVISIONER, WORKER
from horizon.core.platform.key_service import KeyServiceError
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints import provisioner
from horizon.entrypoints.provisioner import Stores, open_stores, run_due
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application.clickhouse_users import make_users
from horizon.modules.tenancy.domain.clickhouse_users import WAIT_AT_MOST
from horizon.modules.tenancy.domain.tenant_requests import (
    A_DAY_AT_MOST,
    ATTEMPT_TIMEOUT,
    LEASE,
    MAX_ATTEMPTS,
    OPEN_AT_MOST,
)

pytestmark = pytest.mark.integration

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]  # the `connect` fixture
Fault = BaseException | None


class Stopped(BaseException):
    """The process is killed: nothing after it runs, not even what says how the attempt went."""


class Faulty(InMemoryOrganizations):
    """Organizations, a key service and ClickHouse that fail where a test says so."""

    def __init__(self) -> None:
        super().__init__()
        self.before: dict[str, Fault] = {}  # by step: `organization`, `key`, `users` (asking for them)
        self.after: dict[str, Fault] = {}
        self.users: list[uuid.UUID] = []

    @asynccontextmanager
    async def step(self, name: str) -> Any:  # noqa: ANN401
        if (fault := self.before.get(name)) is not None:
            raise fault
        yield
        if (fault := self.after.get(name)) is not None:
            raise fault

    async def create(self, alias: str, tenant_id: uuid.UUID) -> tenancy.Organization:
        async with self.step("organization"):
            return await super().create(alias, tenant_id)
        raise AssertionError

    async def create_key(self, tenant_id: uuid.UUID) -> None:
        async with self.step("key"):
            await no_key(tenant_id)

    async def create_users(self, tenant_id: uuid.UUID) -> None:
        async with self.step("users"):
            self.users.append(tenant_id)

    @property
    def stores(self) -> Stores:
        return Stores(self, self.create_key, self.create_users)


async def ask(http: httpx.AsyncClient, slug: str = "acme", name: str = "Acme Foods") -> dict[str, Any]:
    answer = await http.post("/tenant-requests", json={"slug": slug, "name": name})
    assert answer.status_code == 202, answer.text
    found: dict[str, Any] = answer.json()
    return found


async def refused(http: httpx.AsyncClient, slug: str, name: str) -> tuple[int, str]:
    answer = await http.post("/tenant-requests", json={"slug": slug, "name": name})
    return answer.status_code, answer.json()["code"]


async def attempt(stores: Stores) -> list[str]:
    async with work_as(PROVISIONER) as work:
        return await run_due(work, stores)


async def as_admin(connect: Connect, database: str, sql: str, *args: object) -> list[asyncpg.Record]:
    connection = await connect(ADMIN, database)  # a superuser: it sees every tenant's rows
    try:
        return list(await connection.fetch(sql, *args))
    finally:
        await connection.close()


async def make_due(connect: Connect, database: str) -> None:
    """The wait before the next attempt, or a lease, is over."""
    await as_admin(
        connect,
        database,
        "UPDATE tenancy.tenant_requests SET next_attempt_at = now() - interval '1 second', "
        "leased_until = CASE WHEN leased_until IS NOT NULL THEN now() - interval '1 second' END WHERE ended_at IS NULL",
    )


async def tenants(connect: Connect, database: str) -> list[tuple[str, str]]:
    return [
        (row["slug"], row["name"])
        for row in await as_admin(connect, database, "SELECT slug, name FROM tenancy.tenants")
    ]


async def events(connect: Connect, database: str) -> list[tuple[str, str, str]]:
    rows = await as_admin(
        connect, database, "SELECT action, actor_type, actor_id FROM audit.events ORDER BY occurred_at, action"
    )
    return [(row["action"], row["actor_type"], row["actor_id"]) for row in rows]


# ---- asking, and seeing it become active or why not --------------------------------------------------------- #


def test_a_request_becomes_one_active_tenant(migrated: str, clickhouse_database: str, connect: Connect) -> None:
    """With the users made by a worker, which alone reaches ClickHouse."""

    async def scenario() -> None:
        settings = load_settings(local_database_role=ADMIN)
        clickhouse, admin = ClickHouse.from_settings(settings), admin_credentials(settings)
        identities = TenantIdentities.from_settings(settings)
        assert clickhouse is not None and admin is not None and identities is not None
        await ensure_service_users(clickhouse, admin, identities)
        organizations = Faulty()
        async with (
            console() as http,
            work_as(PROVISIONER) as own,
            work_as(WORKER) as worker,
            open_stores(load_settings(local_database_role=PROVISIONER), own) as real,
        ):
            asked = await ask(http)
            assert (asked["state"], asked["reason"], asked["tenant_id"]) == ("waiting", None, None)
            stores = Stores(organizations, real.create_key, real.create_users)
            asking = asyncio.create_task(attempt(stores))
            due = "SELECT tenant_id FROM core.due_work WHERE kind = 'clickhouse-users'"
            async with asyncio.timeout(20):
                while not (rows := await as_admin(connect, migrated, due)):
                    await asyncio.sleep(0.05)
            # It says so only when they are there.
            assert (await http.get(f"/tenant-requests/{asked['id']}")).json()["state"] == "creating"
            await make_users(worker, clickhouse, identities, TenantContext(rows[0]["tenant_id"]))
            assert await asking == ["done"]

            seen = (await http.get(f"/tenant-requests/{asked['id']}")).json()
            tenant = (await http.get(f"/tenants/{seen['tenant_id']}")).json()
            assert (seen["state"], seen["attempts"]) == ("done", 1)
            assert (tenant["slug"], tenant["name"], tenant["status"]) == ("acme", "Acme Foods", "active")
            assert await attempt(stores) == []

        rows = await as_admin(connect, migrated, "SELECT kind FROM core.due_work WHERE tenant_id = $1", tenant["id"])
        assert {row["kind"] for row in rows} == {
            *("daily-usage", "daily-audit", "members-sync", "clickhouse-users"),
            *("projection-retention", "plan-retention", "run-retention"),
        }
        reader = await identities.reader(uuid.UUID(tenant["id"]))  # its password and its tenant setting work
        assert await clickhouse.query(reader, "SELECT count() AS n FROM forecast") == [{"n": 0}]
        await clickhouse.aclose()

        # What the `preview` job of ci looks for finds this tenant, and says so of one that nobody asked for.
        assert await console_tenant.in_the_database("acme") == uuid.UUID(tenant["id"])
        await console_tenant.in_clickhouse(uuid.UUID(tenant["id"]))
        await make_tenant("made-by-hand")
        for slug, why in (("made-by-hand", "asked for it"), ("nobody", "0 active tenants")):
            with pytest.raises(console_tenant.CheckFailed, match=why):
                await console_tenant.in_the_database(slug)

    asyncio.run(scenario())


FAILURES: list[tuple[str, Exception, str, str]] = [
    ("organization", tenancy.OrganizationConflict("synthetic"), "failed", "organization_conflict"),
    ("organization", tenancy.IdentityProviderRefused("synthetic"), "failed", "identity_provider_refused"),
    ("organization", tenancy.IdentityProviderUnavailable("synthetic"), "waiting", "identity_provider_unavailable"),
    ("key", KeyServiceError("synthetic"), "waiting", "key_service_unavailable"),
    ("users", tenancy.ClickHouseUsersNotMade("synthetic"), "waiting", "clickhouse_unavailable"),
    ("users", RuntimeError("synthetic"), "waiting", "unexpected"),
    ("key", TimeoutError(), "waiting", "unexpected"),
]


@pytest.mark.parametrize(("step", "error", "state", "reason"), FAILURES, ids=lambda one: str(one)[:40])
def test_each_failure_has_its_reason(migrated: str, step: str, error: Exception, state: str, reason: str) -> None:
    async def scenario() -> dict[str, Any]:
        world = Faulty()
        world.before[step] = error
        async with console() as http:
            asked = await ask(http)
            assert await attempt(world.stores) == [state]
            seen: dict[str, Any] = (await http.get(f"/tenant-requests/{asked['id']}")).json()
            return seen

    seen = asyncio.run(scenario())
    assert (seen["state"], seen["reason"]) == (state, reason)
    assert (seen["ended_at"] is not None) == (state == "failed")
    assert "synthetic" not in str(seen)  # another system's words are not shown


def test_the_log_says_what_failed(migrated: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The screen has a reason in words; whoever corrects it needs the error."""
    said: list[dict[str, Any]] = []
    monkeypatch.setattr(provisioner.logger, "warning", lambda message, **more: said.append(more["extra"]))

    async def scenario() -> None:
        world = Faulty()
        world.before["users"] = tenancy.ClickHouseUsersNotMade("no worker made them in 75 s")
        async with console() as http:
            await ask(http)
            await attempt(world.stores)

    asyncio.run(scenario())
    [one] = said
    assert "no worker made them" in one["error"] and one["reason"] == "clickhouse_unavailable"
    assert "acme" not in str(one).lower()


def test_users_that_are_not_made_in_time_are_an_outage(
    migrated: str, connect: Connect, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No worker runs. What was asked for stays asked for, and the next attempt finds the users."""
    assert WAIT_AT_MOST < ATTEMPT_TIMEOUT
    real = tenancy.have_users_made
    monkeypatch.setattr(tenancy, "have_users_made", partial(real, wait=timedelta(seconds=0.3), every=timedelta(0)))

    async def scenario() -> None:
        organizations = Faulty()
        async with (
            console() as http,
            work_as(PROVISIONER) as own,
            open_stores(load_settings(local_database_role=PROVISIONER), own) as opened,
        ):
            stores = Stores(organizations, opened.create_key, opened.create_users)
            asked = await ask(http)
            for _ in range(2):
                assert await attempt(stores) == ["waiting"]
                seen = (await http.get(f"/tenant-requests/{asked['id']}")).json()
                assert seen["reason"] == "clickhouse_unavailable"
                await make_due(connect, migrated)
            due = "SELECT count(*) AS n FROM core.due_work WHERE kind = 'clickhouse-users'"
            assert [row["n"] for row in await as_admin(connect, migrated, due)] == [1]

            await as_admin(
                connect, migrated, "INSERT INTO tenancy.clickhouse_users (tenant_id) SELECT id FROM tenancy.tenants"
            )
            assert await attempt(stores) == ["done"]

    asyncio.run(scenario())


def test_an_attempt_that_hangs_ends_before_its_lease(migrated: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ATTEMPT_TIMEOUT < LEASE
    monkeypatch.setattr(tenancy, "ATTEMPT_TIMEOUT", timedelta(seconds=0.3))

    async def hang(tenant_id: uuid.UUID) -> None:
        await asyncio.sleep(60)

    async def scenario() -> None:
        world = Faulty()
        async with console() as http:
            asked = await ask(http)
            async with asyncio.timeout(20):
                assert await attempt(Stores(world, no_key, hang)) == ["waiting"]
            assert (await http.get(f"/tenant-requests/{asked['id']}")).json()["reason"] == "unexpected"

    asyncio.run(scenario())


def test_an_outage_is_tried_again_and_then_fails(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        world = Faulty()
        world.before["key"] = KeyServiceError("synthetic")
        async with console() as http:
            asked = await ask(http)
            for number in range(1, MAX_ATTEMPTS + 1):
                assert await attempt(world.stores) == ["failed" if number == MAX_ATTEMPTS else "waiting"]
                assert await attempt(world.stores) == []  # not before its time
                await make_due(connect, migrated)
            seen = (await http.get(f"/tenant-requests/{asked['id']}")).json()
        assert (seen["state"], seen["reason"], seen["attempts"]) == ("failed", "key_service_unavailable", MAX_ATTEMPTS)
        assert await tenants(connect, migrated) == []

    asyncio.run(scenario())


def test_an_outage_that_ends_leaves_a_tenant(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        world = Faulty()
        world.before["users"] = tenancy.ClickHouseUsersNotMade("synthetic")
        async with console() as http:
            asked = await ask(http)
            assert await attempt(world.stores) == ["waiting"]
            world.before.clear()
            await make_due(connect, migrated)
            assert await attempt(world.stores) == ["done"]
            assert (await http.get(f"/tenant-requests/{asked['id']}")).json()["reason"] is None

    asyncio.run(scenario())


def test_a_taken_or_invalid_slug_is_refused(migrated: str) -> None:
    async def scenario() -> None:
        await make_tenant("acme", "Acme Foods")
        async with console() as http:
            assert await refused(http, "acme", "Another") == (409, "tenant_slug_taken")
            assert await refused(http, "acme", "Acme Foods") == (409, "tenant_slug_taken")
            assert await refused(http, "Not a slug", "Globex") == (422, "invalid_slug")
            assert await refused(http, "globex", "  ") == (422, "invalid_tenant_name")
            assert (await http.get("/tenant-requests")).json()["items"] == []
            assert (await http.get(f"/tenant-requests/{uuid.uuid4()}")).json()["code"] == "tenant_request_not_found"

    asyncio.run(scenario())


def test_the_provisioner_checks_again(migrated: str, connect: Connect) -> None:
    """What a console that was taken over writes, past the checks of its routes."""

    async def write(slug: str, name: str) -> None:
        connection = await connect(CONSOLE, migrated)
        try:
            await connection.execute(
                "INSERT INTO tenancy.tenant_requests (id, slug, name, requested_by) VALUES ($1, $2, $3, 'x')",
                *(uuid.uuid4(), slug, name),
            )
        finally:
            await connection.close()

    async def scenario() -> None:
        await make_tenant("acme", "Acme Foods")
        await write("acme", "Another")
        await write("globex", "   ")
        with pytest.raises(asyncpg.CheckViolationError):
            await write("../globex", "Globex")
        world = Faulty()
        assert await attempt(world.stores) == ["failed", "failed"]
        assert (world.by_alias, world.users) == ({}, [])  # nothing is left in the identity provider
        async with console() as http:
            found = (await http.get("/tenant-requests")).json()["items"]
        assert {one["slug"]: one["reason"] for one in found} == {"acme": "slug_taken", "globex": "invalid_request"}
        assert await tenants(connect, migrated) == [("acme", "Acme Foods")]

    asyncio.run(scenario())


def test_a_request_never_touches_a_tenant_that_no_request_made(migrated: str, connect: Connect) -> None:
    """A console that was taken over names a customer's own slug and name, which it can read in the directory."""

    async def scenario() -> None:
        acme = await make_tenant("acme", "Acme Foods")
        await as_admin(
            connect,
            migrated,
            "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at, attempts) "
            "VALUES ($1, 'daily-usage', 'daily', '2026-01-01', 2)",
            acme.tenant_id,
        )
        before = await events(connect, migrated)
        connection = await connect(CONSOLE, migrated)
        try:
            await connection.execute(
                "INSERT INTO tenancy.tenant_requests (id, slug, name, requested_by) "
                "VALUES (gen_random_uuid(), 'acme', 'Acme Foods', 'x')"
            )
        finally:
            await connection.close()
        world = Faulty()
        world.by_alias["acme"] = tenancy.Organization("synthetic", "acme", acme.tenant_id)

        assert await attempt(world.stores) == ["failed"]
        async with console() as http:
            [seen] = (await http.get("/tenant-requests")).json()["items"]
        assert (seen["reason"], seen["tenant_id"]) == ("slug_taken", None)
        assert world.users == []  # its ClickHouse users keep their passwords
        assert await events(connect, migrated) == before
        due = await as_admin(connect, migrated, "SELECT kind, due_at, attempts FROM core.due_work")
        assert [(row["kind"], row["due_at"].year, row["attempts"]) for row in due] == [("daily-usage", 2026, 2)]
        assert "acme" in world.by_alias

    asyncio.run(scenario())


def test_the_provisioner_postpones_no_tenants_work(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        connection = await connect(PROVISIONER, migrated)
        try:
            for statement in (
                "UPDATE core.due_work SET due_at = '2099-01-01'",
                "UPDATE core.due_work SET leased_until = now()",
                "DELETE FROM core.due_work",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await connection.execute(statement)
        finally:
            await connection.close()

    asyncio.run(scenario())


# ---- a stop half-way, and two at once ----------------------------------------------------------------------- #


@pytest.mark.parametrize("step", ["take", "organization", "key", "enrolment", "users"])
def test_a_stop_after_each_step_is_completed(
    migrated: str, connect: Connect, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    async def scenario() -> None:
        world = Faulty()
        enrol = provisioner.enrol_tenant

        async def stop_after_enrolment(*args: Any) -> None:  # noqa: ANN401
            await enrol(*args)
            raise Stopped

        world.after[step] = Stopped()
        if step == "take":
            world.before["organization"] = Stopped()
        with monkeypatch.context() as patched:
            if step == "enrolment":
                patched.setattr(provisioner, "enrol_tenant", stop_after_enrolment)
            async with console() as http:
                asked = await ask(http)
                with pytest.raises(Stopped):
                    await attempt(world.stores)
                assert (await http.get(f"/tenant-requests/{asked['id']}")).json()["state"] == "creating"
        world.before.clear()
        world.after.clear()
        assert await attempt(world.stores) == []  # its lease goes on
        await make_due(connect, migrated)
        assert await attempt(world.stores) == ["done"]

        assert await tenants(connect, migrated) == [("acme", "Acme Foods")]
        assert len(world.by_alias) == 1 and len(set(world.users)) == 1
        assert sorted(action for action, *_ in await events(connect, migrated)) == [
            "tenant.created",
            "tenant.requested",
        ]

    asyncio.run(scenario())


def test_two_provisioners_make_one_tenant(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        world = Faulty()
        async with console() as http:
            await ask(http)
            await ask(http, "globex", "Globex")
        states = await asyncio.gather(*(attempt(world.stores) for _ in range(4)))
        assert sorted(state for each in states for state in each) == ["done", "done"]
        assert sorted(await tenants(connect, migrated)) == [("acme", "Acme Foods"), ("globex", "Globex")]
        assert len(world.users) == 2

    asyncio.run(scenario())


def test_an_attempt_that_lost_its_lease_says_nothing(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        world = Faulty()
        async with console() as http, work_as(PROVISIONER) as work:
            asked = await ask(http)
            first = await tenancy.take_request(work)
            await make_due(connect, migrated)
            second = await tenancy.take_request(work)
            assert first is not None and second is not None and (first.attempts, second.attempts) == (1, 2)
            assert await provisioner.carry_out(work, world.stores, second) == "done"
            with pytest.raises(tenancy.LeaseLost):
                await provisioner.carry_out(work, world.stores, first)
            assert (await http.get(f"/tenant-requests/{asked['id']}")).json()["state"] == "done"
        assert [action for action, *_ in await events(connect, migrated)].count("tenant.requested") == 1
        assert len(await tenants(connect, migrated)) == 1

    asyncio.run(scenario())


def test_two_equal_requests_are_one(migrated: str) -> None:
    async def scenario() -> None:
        async with console() as http:
            asked = await asyncio.gather(*(ask(http) for _ in range(5)))
            assert len({one["id"] for one in asked}) == 1
            assert await refused(http, "acme", "Another") == (409, "tenant_request_open")
            assert len((await http.get("/tenant-requests")).json()["items"]) == 1

    asyncio.run(scenario())


def test_the_database_allows_one_open_request_per_slug(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        connection = await connect(CONSOLE, migrated)
        sql = "INSERT INTO tenancy.tenant_requests (id, slug, name, requested_by) VALUES ($1, 'acme', $2, 'x')"
        try:
            await connection.execute(sql, uuid.uuid4(), "Acme Foods")
            with pytest.raises(asyncpg.UniqueViolationError):
                await connection.execute(sql, uuid.uuid4(), "Another")
        finally:
            await connection.close()

    asyncio.run(scenario())


def test_a_repeat_completes_a_failed_request(migrated: str, connect: Connect) -> None:
    """Also when the tenant's row exists and only ClickHouse was missing."""

    async def scenario() -> None:
        world = Faulty()
        world.before["users"] = tenancy.ClickHouseUsersNotMade("synthetic")
        async with console() as http:
            first = await ask(http)
            for _ in range(MAX_ATTEMPTS):
                await attempt(world.stores)
                await make_due(connect, migrated)
            failed = (await http.get(f"/tenant-requests/{first['id']}")).json()
            assert failed["state"] == "failed" and failed["tenant_id"] is not None
            assert await refused(http, "acme", "Another") == (409, "tenant_slug_taken")

            world.before.clear()
            again = await ask(http)
            assert again["id"] != first["id"]
            assert await attempt(world.stores) == ["done"]
            done = (await http.get(f"/tenant-requests/{again['id']}")).json()
            assert (done["state"], done["tenant_id"], done["repeated_by"]) == ("done", failed["tenant_id"], None)
            first_now = (await http.get(f"/tenant-requests/{first['id']}")).json()
            assert first_now["repeated_by"] == again["id"]  # so the screen leads there, and offers no other repeat
            assert await refused(http, "acme", "Acme Foods") == (409, "tenant_slug_taken")  # it is complete now
        assert await tenants(connect, migrated) == [("acme", "Acme Foods")]
        assert sorted(action for action, *_ in await events(connect, migrated)) == [
            "tenant.created",
            "tenant.requested",
            "tenant.requested",
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize("name", ["Acme Foods", "Another"])
def test_the_command_and_a_request_at_once(migrated: str, connect: Connect, name: str) -> None:
    async def command(world: Faulty) -> str:
        async with work_as(API) as work:
            try:
                await tenancy.create_tenant(
                    work,
                    slug="acme",
                    name=name,
                    actor=Actor.operator("create-tenant"),
                    organizations=world,
                    create_key=no_key,
                )
            except tenancy.TenantSlugTaken:
                return "failed"
            return "done"

    async def scenario() -> None:
        world = Faulty()
        async with console() as http:
            await ask(http)
        by_command, [by_request] = await asyncio.gather(command(world), attempt(world.stores))
        # One of them made it. The command takes one of the same name for its own; a request only what a request made.
        assert "done" in (by_command, by_request)
        if name == "Another":
            assert sorted((by_command, by_request)) == ["done", "failed"]
        assert len(await tenants(connect, migrated)) == len(world.by_alias) == 1

    asyncio.run(scenario())


# ---- who asked ---------------------------------------------------------------------------------------------- #


def test_the_tenants_log_names_who_asked(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        async with console() as http:
            asked = await ask(http)
            assert asked["requested_by"] == ADMIN_ID
            assert await attempt(Faulty().stores) == ["done"]
            tenant = (await http.get(f"/tenant-requests/{asked['id']}")).json()["tenant_id"]
        rows = await as_admin(
            connect,
            migrated,
            "SELECT tenant_id::text, action, actor_type, actor_id, target_id, details::text AS details, ip "
            "FROM audit.events ORDER BY action",
        )
        assert [(row["tenant_id"], row["action"], row["actor_type"], row["actor_id"]) for row in rows] == [
            (tenant, "tenant.created", "platform_admin", ADMIN_ID),
            (tenant, "tenant.requested", "platform_admin", ADMIN_ID),
        ]
        assert asked["id"] in rows[0]["details"] and rows[1]["target_id"] == asked["id"]
        assert '"outcome": "done"' in rows[1]["details"] and '"requested_at"' in rows[1]["details"]
        assert "Acme" not in "".join(row["details"] for row in rows)

    asyncio.run(scenario())


def test_a_failed_request_keeps_who_asked(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        world = Faulty()
        world.before["organization"] = tenancy.IdentityProviderRefused("synthetic")
        async with console() as http:
            await ask(http)
            assert await attempt(world.stores) == ["failed"]
            [seen] = (await http.get("/tenant-requests")).json()["items"]
        assert (seen["requested_by"], seen["state"], seen["tenant_id"]) == (ADMIN_ID, "failed", None)
        assert await events(connect, migrated) == []  # there is no tenant, so no log of one

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE tenancy.tenant_requests SET requested_by = 'nobody'",
        "UPDATE tenancy.tenant_requests SET state = 'done'",
        "DELETE FROM tenancy.tenant_requests",
        "INSERT INTO tenancy.tenant_requests (id, slug, name, requested_by, state) "
        "VALUES (gen_random_uuid(), 'rogue', 'Rogue', 'x', 'done')",
        "INSERT INTO tenancy.tenant_requests (id, slug, name, requested_by, requested_at) "
        "VALUES (gen_random_uuid(), 'rogue', 'Rogue', 'x', now())",
    ],
)
def test_the_console_cannot_change_a_request(migrated: str, connect: Connect, statement: str) -> None:
    async def scenario() -> None:
        async with console() as http:
            await ask(http)
        connection = await connect(CONSOLE, migrated)
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await connection.execute(statement)
        finally:
            await connection.close()

    asyncio.run(scenario())


# ---- what bounds it ----------------------------------------------------------------------------------------- #


def test_no_more_than_so_many_wait(migrated: str) -> None:
    async def scenario() -> None:
        async with console() as http:
            for number in range(OPEN_AT_MOST):
                await ask(http, f"tenant-{number}")
            assert await refused(http, "one-more", "One more") == (409, "tenant_requests_full")
            page = (await http.get("/tenant-requests", params={"limit": 15})).json()
            rest = (await http.get("/tenant-requests", params={"limit": 15, "cursor": page["next_cursor"]})).json()
            slugs = [one["slug"] for one in (*page["items"], *rest["items"])]
            assert slugs == [f"tenant-{number}" for number in reversed(range(OPEN_AT_MOST))]
            assert rest["next_cursor"] is None

    asyncio.run(scenario())


ENDED = (
    "INSERT INTO tenancy.tenant_requests (id, slug, name, requested_by, state, ended_at, first_attempt_at) "
    "SELECT gen_random_uuid(), 'old-' || n, 'Old', 'x', 'done', now() - $2::interval, now() - $2::interval "
    "FROM generate_series(1, $1) n"
)


def test_no_more_than_so_many_tenants_a_day(migrated: str, connect: Connect) -> None:
    """The provisioner holds to it, so a console that was taken over cannot pass it."""

    async def scenario() -> None:
        await as_admin(connect, migrated, ENDED, A_DAY_AT_MOST, timedelta(hours=23))
        world = Faulty()
        async with console() as http:
            asked = await ask(http)
            assert await attempt(world.stores) == []
            seen = (await http.get(f"/tenant-requests/{asked['id']}")).json()
            assert (seen["state"], seen["reason"], seen["attempts"]) == ("waiting", "daily_limit", 0)

            await as_admin(
                connect,
                migrated,
                "UPDATE tenancy.tenant_requests SET first_attempt_at = first_attempt_at - interval '2 hours'",
            )
            await make_due(connect, migrated)
            assert await attempt(world.stores) == ["done"]

    asyncio.run(scenario())


def test_the_day_counts_what_was_begun_and_not_only_what_ended(migrated: str, connect: Connect) -> None:
    """During an outage nothing ends for 20 minutes, while each first attempt makes a tenant."""

    async def scenario() -> None:
        await as_admin(connect, migrated, ENDED, A_DAY_AT_MOST - 1, timedelta(hours=1))
        world = Faulty()
        world.before["users"] = tenancy.ClickHouseUsersNotMade("synthetic")
        async with console() as http:
            await ask(http)
            await ask(http, "globex", "Globex")
            assert await attempt(world.stores) == ["waiting"]  # the first is begun, the second is not
            assert await tenants(connect, migrated) == [("acme", "Acme Foods")]
            await make_due(connect, migrated)
            world.before.clear()
            assert await attempt(world.stores) == ["done"]  # what was begun goes on
            assert await tenants(connect, migrated) == [("acme", "Acme Foods")]

    asyncio.run(scenario())


def test_requests_that_made_nothing_do_not_use_up_the_day(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        await as_admin(connect, migrated, ENDED, A_DAY_AT_MOST, timedelta(hours=1))
        await as_admin(
            connect,
            migrated,
            "UPDATE tenancy.tenant_requests SET state = 'failed', reason = 'identity_provider_refused'",
        )
        async with console() as http:
            await ask(http)
        assert await attempt(Faulty().stores) == ["done"]

    asyncio.run(scenario())


def test_the_database_lets_no_more_than_so_many_wait(migrated: str, connect: Connect) -> None:
    """Whoever inserts them: here the console's role, past the route, and many at once."""

    async def insert(number: int) -> bool:
        connection = await connect(CONSOLE, migrated)
        try:
            await connection.execute(
                "INSERT INTO tenancy.tenant_requests (id, slug, name, requested_by) "
                "VALUES (gen_random_uuid(), $1, 'Synthetic', 'x')",
                f"tenant-{number}",
            )
        except asyncpg.ProgramLimitExceededError:
            return False
        finally:
            await connection.close()
        return True

    async def scenario() -> None:
        made = await asyncio.gather(*(insert(number) for number in range(OPEN_AT_MOST + 5)))
        assert sum(made) == OPEN_AT_MOST

    asyncio.run(scenario())


@pytest.mark.parametrize("state", ["waiting", "creating"])
def test_a_request_that_nobody_works_on_says_so(migrated: str, connect: Connect, state: str) -> None:
    async def scenario() -> None:
        async with console() as http, work_as(PROVISIONER) as work:
            asked = await ask(http)
            if state == "creating":
                await tenancy.take_request(work)
            path = f"/tenant-requests/{asked['id']}"
            assert (await http.get(path)).json()["late"] is False
            await as_admin(
                connect,
                migrated,
                "UPDATE tenancy.tenant_requests SET next_attempt_at = now() - interval '6 minutes', "
                "leased_until = CASE WHEN leased_until IS NOT NULL THEN now() - interval '6 minutes' END",
            )
            seen = (await http.get(path)).json()
            assert (seen["state"], seen["late"]) == (state, True)

    asyncio.run(scenario())


def test_a_request_is_forgotten_90_days_after_it_ended(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        await as_admin(connect, migrated, ENDED, 3, timedelta(days=91))
        await as_admin(connect, migrated, ENDED, 2, timedelta(days=89))
        async with console() as http:
            await ask(http)
        async with work_as(PROVISIONER) as work:
            assert await tenancy.forget_requests(work) == 3
            assert await tenancy.forget_requests(work) == 0
        connection = await connect(PROVISIONER, migrated)
        try:  # and the database keeps the others, whatever the code asks
            assert await connection.execute("DELETE FROM tenancy.tenant_requests") == "DELETE 0"
        finally:
            await connection.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("state", ["waiting", "creating", "put off"])
def test_the_backlog_counts_every_request_that_has_not_ended(migrated: str, connect: Connect, state: str) -> None:
    """The alert reads both: one put off by the limit of a day is not due, and still waits."""

    async def scenario() -> tuple[tenancy.Backlog, tenancy.Backlog]:
        async with console() as http, work_as(PROVISIONER) as work:
            empty = await tenancy.request_backlog(work)
            await ask(http)
            await ask(http, "other", "Other Foods")
            await as_admin(
                connect,
                migrated,
                "UPDATE tenancy.tenant_requests SET requested_at = now() - interval '1 hour', state = $1, "
                "leased_until = now() + $2::interval, next_attempt_at = now() + $3::interval WHERE slug = 'acme'",
                "creating" if state == "creating" else "waiting",
                timedelta(minutes=-7) if state == "creating" else None,
                timedelta(minutes=10 if state == "put off" else -7),
            )
            return empty, await tenancy.request_backlog(work)

    empty, backlog = asyncio.run(scenario())

    assert empty == tenancy.Backlog(lag=0, waiting=0)
    assert backlog.waiting == pytest.approx(3600, abs=60)
    # The other request is due since it was asked for, seconds ago.
    assert backlog.lag == pytest.approx(0 if state == "put off" else 420, abs=60)


# ---- the process ---------------------------------------------------------------------------------------------- #


def test_it_opens_no_port(migrated: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """From its start to its stop, with a request to carry out: Python tells of every socket that is bound."""
    bound: list[object] = []
    watching = False

    def watch(event: str, args: tuple[object, ...]) -> None:
        if watching and event == "socket.bind":
            bound.append(args[1])

    sys.addaudithook(watch)  # for good: a hook cannot be taken away
    ready = tmp_path / "ready"
    monkeypatch.setattr(provisioner, "READY_FILE", ready)
    monkeypatch.setattr(provisioner, "TICK_SECONDS", 0.05)
    monkeypatch.setenv("HORIZON_OIDC_ISSUER", "http://127.0.0.1:9/realms/horizon")  # nobody listens there

    async def scenario() -> str:
        nonlocal watching
        async with console() as http:
            asked = await ask(http)
            stop = asyncio.Event()
            watching = True  # the event loop has its own pair of sockets by now
            running = asyncio.create_task(
                provisioner.run_provisioner(load_settings(local_database_role=PROVISIONER), stop)
            )
            async with asyncio.timeout(20):
                while not ready.exists():
                    await asyncio.sleep(0.05)
            stop.set()
            await running
            watching = False
            return str((await http.get(f"/tenant-requests/{asked['id']}")).json()["reason"])

    assert asyncio.run(scenario()) == "identity_provider_unavailable"  # it looked, and said what it met
    assert bound == []
