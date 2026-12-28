"""Tenant admins are told before a certificate or the client secret of their connection ends (issue #546): the
scheduler's tick on fixed days, the outbox, the notices and the mail, on a migrated throwaway database.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import text
from test_ingestion import new_tenant
from test_migrations import alembic_config
from test_notifications import World, in_world

from horizon.core.db_roles import OWNER
from horizon.core.http.pagination import PageParams
from horizon.core.schedules import put_due, run_due
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.outbox_dispatch import deliver_event
from horizon.entrypoints.scheduler import starters
from horizon.modules.notifications import api as notifications
from horizon.modules.notifications.application import notices
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.domain.sso import GroupRole, Provider, ProviderSettings
from horizon.modules.tenancy.infrastructure import sso_table

pytestmark = pytest.mark.integration

LAST = datetime.now(UTC).date() + timedelta(days=60)
AT_30, AT_7 = (
    datetime.combine(LAST - timedelta(days=days), datetime.min.time(), UTC) + timedelta(hours=12) for days in (30, 7)
)
SETTINGS = ProviderSettings(Provider.ENTRA, client_id="app-of-acme", directory_id="directory-of-acme")


async def member(w: World, tenant: TenantContext, user: str, *roles: str, state: str = "active") -> None:
    await w.change(
        "INSERT INTO tenancy.members (tenant_id, id, user_id, email, roles, state) "
        "VALUES (:tenant, :id, :user, :email, :roles, :state)",
        tenant=tenant.tenant_id,
        id=uuid4(),
        user=user,
        email=f"{user}@example.test",
        roles=list(roles),
        state=state,
    )


async def connect_provider(w: World, tenant: TenantContext, last: date | None = LAST, *, version: int = 1) -> None:
    async with w.api.transaction(tenant) as connection:
        assert await sso_table.put_connection(
            connection,
            tenant.tenant_id,
            SETTINGS,
            (GroupRole("group-of-acme", "viewer"),),
            enabled=True,
            secret_ends_on=last,
            secret=None,
            sign_out=False,
            version=version,
        )
        await put_due(connection, tenant.tenant_id, tenancy.REMINDER_KIND, "sso", datetime.now(UTC))


async def tick(w: World, now: datetime) -> None:
    kinds = starters(w.api, cast(Any, None), cast(Any, None))  # as the scheduler registers it: it starts no workflow
    only = {tenancy.REMINDER_KIND: kinds[tenancy.REMINDER_KIND]}
    assert (await run_due(w.api.engine, only, now=now)).failed == 0


async def deliver(w: World, tenant: TenantContext) -> list[dict[str, Any]]:
    """Hand on every event of the tenant that waits. Returns what they say."""
    async with w.work.transaction(tenant) as connection:
        found = await connection.execute(
            text("SELECT event_id, payload FROM core.outbox WHERE topic = :topic AND dispatched_at IS NULL"),
            {"topic": tenancy.SSO_ENDING_TOPIC},
        )
        waiting = [(row.event_id, row.payload) for row in found]
    for event_id, _ in waiting:
        assert await deliver_event(w.work, tenant, event_id, notifications.consumers(w.work))
    return [payload for _, payload in waiting]


async def told(w: World, tenant: TenantContext, user: str) -> list[tuple[str, str, str]]:
    found, _ = await notices.list_notices(w.api, tenant, user, PageParams(10, None), unread=False)
    return [(each.kind.value, each.scope, each.about.path) for each in found]


def test_every_tenant_admin_gets_it_in_the_app_and_by_mail_and_nobody_else(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(w: World) -> None:
        await member(w, w.acme, "ana", "tenant-admin")
        await member(w, w.acme, "bia", "viewer", "tenant-admin")
        await member(w, w.acme, "caio", "planning-admin")
        await member(w, w.acme, "davi", "tenant-admin", state="disabled")
        await connect_provider(w, w.acme)
        await tick(w, AT_30 - timedelta(hours=1))
        assert await deliver(w, w.acme) == []
        await tick(w, AT_30)
        assert len(await deliver(w, w.acme)) == 1
        await tick(w, AT_30 + timedelta(days=1))
        assert await deliver(w, w.acme) == []

        notice = ("sso_ending", LAST.isoformat(), "/admin/sso")
        for user, seen in {"ana": [notice], "bia": [notice], "caio": [], "davi": []}.items():
            assert await told(w, w.acme, user) == seen
        assert [each.value for each in await w.send()] == ["sent", "sent"]
        assert {each.to for each in w.mailer.sent} == {"ana@example.test", "bia@example.test"}
        assert all(f"{LAST:%d/%m/%Y}" in each.body and "/admin/sso" in each.body for each in w.mailer.sent)

        await tick(w, AT_7 + timedelta(days=1))  # a day late
        assert len(await deliver(w, w.acme)) == 1
        assert await told(w, w.acme, "ana") == [notice, notice]

    in_world(tenants, scenario)


def test_two_schedulers_tell_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await connect_provider(w, w.acme)
        looks = [tenancy.remind_of_sso(w.api, w.acme, "sso", AT_30) for _ in range(4)]
        assert set(await asyncio.gather(*looks)) == {AT_7}
        assert len(await deliver(w, w.acme)) == 1
        await connect_provider(w, w.acme, version=2)  # another change of the connection does not tell it again
        await tick(w, AT_30 + timedelta(days=9))
        assert await deliver(w, w.acme) == []

    in_world(tenants, scenario)


def test_a_tenant_reminds_only_its_own_admins(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await member(w, w.acme, "ana", "tenant-admin")
        await member(w, w.globex, "gil", "tenant-admin")
        await connect_provider(w, w.acme)
        assert await tenancy.remind_of_sso(w.api, w.globex, "sso", AT_30) is None  # it does not see acme's connection
        await tick(w, AT_30)
        for tenant in (w.acme, w.globex):
            await deliver(w, tenant)
        assert len(await told(w, w.acme, "ana")) == 1
        assert await told(w, w.globex, "gil") == []

    in_world(tenants, scenario)


def test_an_event_and_a_notice_hold_no_setting_of_the_connection(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await member(w, w.acme, "ana", "tenant-admin")
        await connect_provider(w, w.acme)
        await tick(w, AT_30)
        [payload] = await deliver(w, w.acme)
        assert set(payload) == {"days_left"} and isinstance(payload["days_left"], int)
        await w.send()
        async with w.owner.engine.connect() as connection:
            rows = (await connection.execute(text("SELECT to_jsonb(n) FROM notifications.notices n"))).scalars().all()
        shown = json.dumps(rows) + "".join(each.subject + each.body for each in w.mailer.sent)
        assert "acme" not in shown

    in_world(tenants, scenario)


def test_a_secret_without_an_end_leaves_nothing_due(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await connect_provider(w, w.acme, None)
        await tick(w, AT_30)
        async with w.api.engine.connect() as connection:
            left = await connection.execute(text("SELECT 1 FROM core.due_work WHERE kind = 'sso-reminder'"))
            assert left.first() is None

    in_world(tenants, scenario)


def test_the_migration_enrols_the_connections_that_exist(
    migrated: str, tenants: list[TenantContext], connect: Callable[..., Any]
) -> None:
    with_one, _ = (asyncio.run(new_tenant(tenants, slug)).tenant_id for slug in ("acme", "globex"))
    command.downgrade(alembic_config(), "4e9a7c2d5b81")

    async def owner(*statements: str) -> list[Any]:
        connection = await connect(OWNER, migrated)
        try:
            return [await connection.fetch(statement) for statement in statements]
        finally:
            await connection.close()

    asyncio.run(
        owner(
            "ALTER TABLE tenancy.sso_connections NO FORCE ROW LEVEL SECURITY",
            "INSERT INTO tenancy.sso_connections (tenant_id, provider, settings, pairs, enabled, version, status) "  # noqa: S608
            f"VALUES ('{with_one}', 'google', '{{}}', '[]', true, 1, 'done')",
            "ALTER TABLE tenancy.sso_connections FORCE ROW LEVEL SECURITY",
        )
    )
    command.upgrade(alembic_config(), "head")
    rows, forced = asyncio.run(
        owner(
            "SELECT tenant_id FROM core.due_work WHERE kind = 'sso-reminder' AND item_id = 'sso' AND due_at <= now()",
            "SELECT relforcerowsecurity FROM pg_class WHERE oid = 'tenancy.sso_connections'::regclass",
        )
    )
    assert [UUID(str(row["tenant_id"])) for row in rows] == [with_one]
    assert forced[0][0] is True
