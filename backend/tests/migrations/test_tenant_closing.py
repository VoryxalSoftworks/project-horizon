"""Closing and reopening a tenant (issue #461, ADR-0026) on a migrated throwaway database, with the identity provider
in memory: the service, the waiting period against direct SQL, API keys, Bridge Agents and the scheduler. The real
Keycloak is in test_tenant_closing_access.py. Run `make up` first."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import asyncpg
import pytest
from members_support import InMemoryDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_agent_enrolment import agent_ca, created, enrol, enrolled, heartbeat, signing  # noqa: F401 - a fixture
from test_api_key_routes import bearing, make
from test_ingestion import new_tenant, runtime
from test_ingestion_gateway import Gateway
from test_upload_routes import Api, with_api

from horizon.core import schedules
from horizon.core.db_roles import ADMIN, API, OFFBOARD
from horizon.core.http import api_keys
from horizon.core.http.pagination import PageParams
from horizon.core.schedules import HOLD, STUCK_AFTER, due_lag, put_due, run_due, stuck_work
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.entrypoints.scheduler import WHILE_CLOSED, starters
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application import closing as closing_service

pytestmark = pytest.mark.integration
ACTOR = audit.Actor.operator("test")
Scenario = Callable[[UnitOfWork, UnitOfWork, TenantContext, InMemoryDirectory], Awaitable[None]]


class Directory(InMemoryDirectory):
    """The members' directory, with organizations that can be disabled."""

    async def enable_organization(self, organization_id: str, *, enabled: bool) -> None:
        self._call("enable_organization")
        for tenant, each in self.organizations.items():
            if each.id == organization_id:
                self.organizations[tenant] = tenancy.Organization(each.id, each.alias, each.tenant_id, enabled)

    def enabled(self, tenant: TenantContext) -> bool:
        return self.organizations[tenant.tenant_id].enabled


def on_a_tenant(tenants: list[TenantContext], scenario: Callable[..., Awaitable[None]]) -> None:
    """Runs `scenario(offboard, api, acme, directory)`: both roles' units of work, a tenant `acme` and its provider."""

    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(OFFBOARD) as (offboard, _), runtime(API) as (api, _):
            await scenario(offboard, api, acme, Directory(acme.tenant_id))

    asyncio.run(main())


async def close(work: UnitOfWork, tenant: TenantContext, directory: Directory, slug: str = "acme") -> tenancy.Closed:
    return await tenancy.close_tenant(work, tenant, slug=slug, reference="REQ-1", actor=ACTOR, directory=directory)


async def reopen(work: UnitOfWork, tenant: TenantContext, directory: Directory, slug: str = "acme") -> bool:
    return await tenancy.reopen_tenant(work, tenant, slug=slug, actor=ACTOR, directory=directory)


async def status(api: UnitOfWork, tenant: TenantContext) -> str:
    return (await tenancy.get_tenant(api, tenant)).status


async def recorded(api: UnitOfWork, tenant: TenantContext) -> list[tuple[str, str]]:
    found, _ = await audit.list_events(api, tenant, audit.EventFilter(), PageParams(limit=50, cursor=None))
    return [(each.action, each.actor_id) for each in reversed(found) if each.action != "tenant.created"]


def test_a_closed_tenant_waits_14_days_and_its_members_are_out(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(offboard: UnitOfWork, api: UnitOfWork, acme: TenantContext, directory: Directory) -> None:
        user = directory.user("a@acme.test", acme.tenant_id)
        closed = await close(offboard, acme, directory)

        assert closed.closing.erase_after - closed.closing.closed_at == timedelta(days=14)
        assert abs(closed.closing.closed_at - datetime.now(UTC)) < timedelta(minutes=5)
        assert (closed.members, user.sessions_ended, directory.enabled(acme)) == (1, 1, False)
        assert await status(api, acme) == "closing"
        assert await recorded(api, acme) == [("tenant.closed", "test")]

    on_a_tenant(tenants, scenario)


def test_a_slug_that_does_not_match_changes_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(offboard: UnitOfWork, api: UnitOfWork, acme: TenantContext, directory: Directory) -> None:
        with pytest.raises(tenancy.TenantSlugMismatch):
            await close(offboard, acme, directory, slug="globex")
        assert (await status(api, acme), directory.enabled(acme)) == ("active", True)
        assert await recorded(api, acme) == []

        await close(offboard, acme, directory)
        with pytest.raises(tenancy.TenantSlugMismatch):
            await reopen(offboard, acme, directory, slug="globex")
        assert (await status(api, acme), directory.enabled(acme)) == ("closing", False)

    on_a_tenant(tenants, scenario)


def test_an_interrupted_or_repeated_closing_keeps_its_date(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(offboard: UnitOfWork, api: UnitOfWork, acme: TenantContext, directory: Directory) -> None:
        directory.fail.append("enable_organization")
        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await close(offboard, acme, directory)
        assert (await status(api, acme), directory.enabled(acme)) == ("closing", True)  # keys are already refused

        completed = await close(offboard, acme, directory)
        assert not directory.enabled(acme)
        assert (await close(offboard, acme, directory)).closing == completed.closing
        assert await recorded(api, acme) == [("tenant.closed", "test")]  # once

    on_a_tenant(tenants, scenario)


def test_reopening_restores_the_tenant_and_a_new_closing_waits_again(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(offboard: UnitOfWork, api: UnitOfWork, acme: TenantContext, directory: Directory) -> None:
        with pytest.raises(tenancy.TenantNotClosed):
            await reopen(offboard, acme, directory)
        first = await close(offboard, acme, directory)
        directory.fail.append("enable_organization")
        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await reopen(offboard, acme, directory)
        assert await reopen(offboard, acme, directory) is False  # the same command again completes it
        assert (await status(api, acme), directory.enabled(acme)) == ("active", True)

        second = await close(offboard, acme, directory)
        assert second.closing.id != first.closing.id
        assert second.closing.erase_after > first.closing.erase_after
        assert await reopen(offboard, acme, directory) is True
        assert [action for action, _ in await recorded(api, acme)] == ["tenant.closed", "tenant.reopened"] * 2

    on_a_tenant(tenants, scenario)


def test_a_reopening_that_ran_meanwhile_is_reported(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(offboard: UnitOfWork, api: UnitOfWork, acme: TenantContext, directory: Directory) -> None:
        async def reopened_meanwhile(organization_id: str) -> list[Any]:
            await reopen(offboard, acme, directory)
            return []

        directory.members_of = reopened_meanwhile  # type: ignore[method-assign]
        with pytest.raises(tenancy.ClosingChanged):
            await close(offboard, acme, directory)
        assert await status(api, acme) == "active"

    on_a_tenant(tenants, scenario)


CHANGES = {
    "an earlier date": ("UPDATE tenancy.closings SET erase_after = now()", "permission denied"),
    "an earlier closing": ("UPDATE tenancy.closings SET closed_at = now() - interval '30 days'", "permission denied"),
    "a date given at the start": (
        "INSERT INTO tenancy.closings (tenant_id, id, reference, erase_after) "
        "VALUES (:tenant, gen_random_uuid(), 'x', now())",
        "permission denied",
    ),
    "a closing deleted": ("DELETE FROM tenancy.closings", "permission denied"),
    "a second closing": (
        "INSERT INTO tenancy.closings (tenant_id, id, reference) VALUES (:tenant, gen_random_uuid(), 'x')",
        "closings_one_open|the tenant is not active",
    ),
    "the status alone": ("UPDATE tenancy.tenants SET status = 'active'", "permission denied"),
    "the triggers off": ("ALTER TABLE tenancy.closings DISABLE TRIGGER ALL", "must be owner"),
    "the triggers skipped": ("SET LOCAL session_replication_role = replica", "permission denied"),
}


@pytest.mark.parametrize("change", CHANGES)
def test_a_closed_tenant_cannot_be_erased_before_its_waiting_period(
    migrated: str, tenants: list[TenantContext], change: str
) -> None:
    """Nothing the command's role can send moves the date."""
    sql, refusal = CHANGES[change]

    async def scenario(offboard: UnitOfWork, api: UnitOfWork, acme: TenantContext, directory: Directory) -> None:
        closed = await close(offboard, acme, directory)
        with pytest.raises(DBAPIError, match=refusal):
            async with offboard.transaction(acme) as connection:
                await connection.execute(text(sql), {"tenant": acme.tenant_id} if ":tenant" in sql else {})
        assert (await close(offboard, acme, directory)).closing == closed.closing

    on_a_tenant(tenants, scenario)


def test_an_administrator_s_insert_or_update_gets_the_database_s_dates_too(
    migrated: str, tenants: list[TenantContext], connect: Callable[[str, str], Awaitable[asyncpg.Connection]]
) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        administrator = await connect(ADMIN, migrated)
        try:
            await administrator.execute("SELECT set_config('app.tenant_id', $1, false)", str(acme.tenant_id))
            await administrator.execute(
                "INSERT INTO tenancy.closings (tenant_id, id, reference, closed_at, erase_after, reopened_at) "
                "VALUES ($1, gen_random_uuid(), 'x', '2020-01-01', '2020-01-15', now())",
                acme.tenant_id,
            )
            for change in ("erase_after = now(), reopened_at = now()", "erase_after = erase_after + interval '1 day'"):
                with pytest.raises(asyncpg.CheckViolationError, match="only by being reopened"):
                    await administrator.execute(f"UPDATE tenancy.closings SET {change}")  # noqa: S608 - fixed
            assert await administrator.fetchval("SELECT status FROM tenancy.tenants") == "closing"
            await administrator.execute("UPDATE tenancy.closings SET reopened_at = '2020-01-01'")
            row = await administrator.fetchrow("SELECT *, now() AS now FROM tenancy.closings")
            with pytest.raises(asyncpg.CheckViolationError, match="reopened once"):
                await administrator.execute("UPDATE tenancy.closings SET reopened_at = NULL")
        finally:
            await administrator.close()
        assert row["erase_after"] - row["closed_at"] == timedelta(days=14)
        assert row["now"] - row["closed_at"] < timedelta(minutes=5)
        assert row["now"] - row["reopened_at"] < timedelta(minutes=5)

    asyncio.run(main())


def test_the_wait_is_14_whole_days_in_any_time_zone_and_starts_with_the_closing(
    migrated: str, tenants: list[TenantContext], connect: Callable[[str, str], Awaitable[asyncpg.Connection]]
) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        connection = await connect(OFFBOARD, migrated)
        try:
            async with connection.transaction():
                began = await connection.fetchval("SELECT now()")
                await connection.execute("SELECT pg_sleep(1)")  # a transaction left open gains no time
                await connection.execute("SET LOCAL TimeZone = 'America/New_York'")
                await connection.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
                row = await connection.fetchrow(
                    "INSERT INTO tenancy.closings (tenant_id, id, reference) VALUES ($1, gen_random_uuid(), 'x') "
                    "RETURNING closed_at, erase_after",
                    acme.tenant_id,
                )
        finally:
            await connection.close()
        administrator = await connect(ADMIN, migrated)
        try:
            body = await administrator.fetchval("SELECT pg_get_functiondef('tenancy.closing_times'::regproc)")
        finally:
            await administrator.close()
        assert row["closed_at"] - began >= timedelta(seconds=1)
        assert row["erase_after"] - row["closed_at"] == timedelta(hours=336)
        assert "336 hours" in body  # calendar days would lose an hour when a zone's clocks go forward

    asyncio.run(main())


def test_the_open_closing_is_found_whatever_the_operator_s_clock_said(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [UUID(int=(9 << 124) | 1), UUID(int=1)]  # the first closing's machine was ahead
    monkeypatch.setattr(closing_service, "uuid7", lambda: ids.pop(0))

    async def scenario(offboard: UnitOfWork, api: UnitOfWork, acme: TenantContext, directory: Directory) -> None:
        await close(offboard, acme, directory)
        await reopen(offboard, acme, directory)
        second = await close(offboard, acme, directory)
        assert (await close(offboard, acme, directory)).closing == second.closing
        assert await reopen(offboard, acme, directory) is True
        assert await status(api, acme) == "active"

    on_a_tenant(tenants, scenario)


def test_a_reopening_during_a_tick_leaves_no_hold(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(offboard: UnitOfWork, api: UnitOfWork, acme: TenantContext, directory: Directory) -> None:
        await close(offboard, acme, directory)
        async with api.engine.begin() as connection:
            await connection.execute(text("DELETE FROM core.due_work"))
            await put_due(connection, acme.tenant_id, "test-kind", "item", datetime.now(UTC) - timedelta(hours=1))
        started: list[str] = []

        async def closed_then_reopened(work: UnitOfWork, context: TenantContext) -> bool:
            await reopen(offboard, acme, directory)  # right after the scheduler read the status
            return False

        async def start(context: TenantContext, item: str, due_at: datetime, now: datetime) -> None:
            started.append(item)

        monkeypatch.setattr(schedules, "tenant_is_active", closed_then_reopened)
        await run_due(api.engine, {"test-kind": start})
        assert started == ["item"]

    on_a_tenant(tenants, scenario)


def test_an_api_key_stops_while_its_tenant_is_closed(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_keys, "REMEMBER", 0.0)  # an accepted key is remembered for 30 s at most

    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        key, other = await make(api, acme), await make(api, globex)
        directory = Directory(acme.tenant_id)

        async def answers() -> tuple[int, int]:
            sent = [await api.http.get("/v1/me", headers=bearing(each)) for each in (key, other)]
            return sent[0].status_code, sent[1].status_code

        assert await answers() == (200, 200)
        async with runtime(OFFBOARD) as (offboard, _):
            await close(offboard, acme, directory)
            assert await answers() == (401, 200)
            await reopen(offboard, acme, directory)
        assert await answers() == (200, 200)  # the same key: it was never revoked

    with_api(scenario)


@pytest.mark.usefixtures("local_lake")
def test_bridge_agents_stop_while_their_tenant_is_closed(
    migrated: str,
    tenants: list[TenantContext],
    agent_ca: Any,  # noqa: ANN401, F811
) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        _, certificate = await enrolled(gateway, acme)
        _, other = await enrolled(gateway, globex)
        pending = await created(acme, "plant 2")
        directory = Directory(acme.tenant_id)

        async with runtime(OFFBOARD) as (offboard, _):
            await close(offboard, acme, directory)
            assert await heartbeat(gateway, certificate) == 401
            assert (await enrol(gateway, str(pending.code))).status_code == 401
            assert await heartbeat(gateway, other) == 204
            await reopen(offboard, acme, directory)
        assert await heartbeat(gateway, certificate) == 204
        assert (await enrol(gateway, str(pending.code))).status_code == 201

    signing(agent_ca, scenario)


def test_a_closed_tenant_s_rows_are_neither_late_nor_stuck(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(offboard: UnitOfWork, api: UnitOfWork, acme: TenantContext, directory: Directory) -> None:
        async with api.engine.begin() as connection:
            await connection.execute(text("DELETE FROM core.due_work"))
            for kind in (billing.DAILY_KIND, audit.AUDIT_KIND):
                await put_due(connection, acme.tenant_id, kind, "item", datetime.now(UTC) - timedelta(days=2))
            # Its starts kept failing before it was closed, so its rows wait for hours and are not on hold yet.
            await connection.execute(
                text("UPDATE core.due_work SET attempts = :failed, leased_until = now() + interval '5 hours'"),
                {"failed": STUCK_AFTER},
            )
        both = {billing.DAILY_KIND: 1, audit.AUDIT_KIND: 1}
        assert await stuck_work(api.engine, while_closed=WHILE_CLOSED) == both

        await close(offboard, acme, directory)

        assert await due_lag(api.engine) == timedelta(0)
        # The daily audit goes on while a tenant is closed, so its failures still need somebody.
        assert await stuck_work(api.engine, while_closed=WHILE_CLOSED) == {audit.AUDIT_KIND: 1}

    on_a_tenant(tenants, scenario)


def test_a_closed_tenant_s_work_waits_and_goes_on_once_reopened(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(offboard: UnitOfWork, api: UnitOfWork, acme: TenantContext, directory: Directory) -> None:
        globex = await new_tenant(tenants, "globex")
        kinds = list(starters(api, cast(Any, None), cast(Any, None)))  # what the scheduler starts, all of it
        started: list[tuple[UUID, str]] = []

        def starter(kind: str) -> Callable[[TenantContext, str, datetime, datetime], Awaitable[None]]:
            async def start(context: TenantContext, item: str, due_at: datetime, now: datetime) -> None:
                started.append((context.tenant_id, kind))

            return start

        async def tick() -> set[tuple[UUID, str]]:
            started.clear()
            found = await run_due(
                api.engine, {kind: starter(kind) for kind in kinds}, per_tenant=50, while_closed=WHILE_CLOSED
            )
            assert (found.started, found.failed) == (len(started), 0)
            return set(started)

        await close(offboard, acme, directory)
        long_ago = datetime.now(UTC) - timedelta(days=2)
        async with api.engine.begin() as connection:
            await connection.execute(text("DELETE FROM core.due_work"))
            for tenant in (acme, globex):
                for kind in kinds:
                    await put_due(connection, tenant.tenant_id, kind, "item", long_ago)

        theirs = {(globex.tenant_id, kind) for kind in kinds}
        assert await tick() == theirs | {(acme.tenant_id, kind) for kind in WHILE_CLOSED}
        assert await tick() == set()  # put off, not taken at every tick
        assert await due_lag(api.engine) == timedelta(0)  # and no alert that the scheduler is late

        async with api.engine.begin() as connection:  # its hold ends: it is looked at again, and waits again
            await connection.execute(text("UPDATE core.due_work SET held_until = now() - interval '1 second'"))
        assert timedelta(0) < await due_lag(api.engine) < HOLD
        assert await tick() == set()

        await reopen(offboard, acme, directory)
        async with api.engine.connect() as connection:
            due = (await connection.execute(text("SELECT DISTINCT due_at FROM core.due_work"))).scalars().all()
        assert due == [long_ago]  # as it was due before, so a schedule recognises its own time
        assert await tick() == {(acme.tenant_id, kind) for kind in kinds if kind not in WHILE_CLOSED}

    on_a_tenant(tenants, scenario)
