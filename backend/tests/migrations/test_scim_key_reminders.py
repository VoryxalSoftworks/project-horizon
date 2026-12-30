"""Tenant admins are told before the key of their company's directory ends (issue #592): the scheduler's tick on fixed
days, the outbox, the notices and the mail, on a migrated throwaway database.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import text
from test_ingestion import new_tenant
from test_migrations import alembic_config
from test_notifications import World, in_world
from test_sso_reminders import member, told

from horizon.core.db_roles import OWNER
from horizon.core.permissions import MATRIX, TENANT_ADMIN, Permission
from horizon.core.schedules import run_due
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.outbox_dispatch import deliver_event
from horizon.entrypoints.scheduler import starters
from horizon.modules.audit.api import Actor
from horizon.modules.identity import api as identity
from horizon.modules.identity.application import keys
from horizon.modules.identity.domain.key_reminders import EndingKey
from horizon.modules.identity.infrastructure import keys_table
from horizon.modules.notifications import api as notifications

pytestmark = pytest.mark.integration
ADMIN = Actor.user("user-admin")


async def make(w: World, tenant: TenantContext, *, days: int = 60) -> EndingKey:
    made = await keys.create_key(
        w.api,
        tenant,
        name="directory-of-acme",
        permissions=[Permission.SCIM_PROVISION],
        days=days,
        held=MATRIX[TENANT_ADMIN],
        actor=ADMIN,
    )
    async with w.api.transaction(tenant) as connection:
        return next(each for each in await keys_table.lock_ending(connection) if each.id == made.info.id)


async def tick(w: World, now: datetime) -> None:
    kinds = starters(w.api, cast(Any, None), cast(Any, None))  # as the scheduler registers it: it starts no workflow
    only = {identity.REMINDER_KIND: kinds[identity.REMINDER_KIND]}
    assert (await run_due(w.api.engine, only, now=now)).failed == 0


async def deliver(w: World, tenant: TenantContext) -> list[dict[str, Any]]:
    """Hand on every event of the tenant that waits. Returns what they say."""
    async with w.work.transaction(tenant) as connection:
        found = await connection.execute(
            text("SELECT event_id, payload FROM core.outbox WHERE topic = :topic AND dispatched_at IS NULL"),
            {"topic": identity.SCIM_KEY_ENDING_TOPIC},
        )
        waiting = [(row.event_id, row.payload) for row in found]
    for event_id, _ in waiting:
        assert await deliver_event(w.work, tenant, event_id, notifications.consumers(w.work))
    return [payload for _, payload in waiting]


def test_every_tenant_admin_gets_it_in_the_app_and_by_mail_and_nobody_else(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(w: World) -> None:
        await member(w, w.acme, "ana", "tenant-admin")
        await member(w, w.acme, "bia", "viewer", "tenant-admin")
        await member(w, w.acme, "caio", "planning-admin")
        await member(w, w.acme, "davi", "tenant-admin", state="disabled")
        key = await make(w, w.acme)
        await tick(w, key.told_at(30) - timedelta(hours=1))
        assert await deliver(w, w.acme) == []
        await tick(w, key.told_at(30))
        assert len(await deliver(w, w.acme)) == 1
        await tick(w, key.told_at(30) + timedelta(days=1))
        assert await deliver(w, w.acme) == []

        notice = ("scim_key_ending", key.last_day.isoformat(), "/admin/sso")
        for user, seen in {"ana": [notice], "bia": [notice], "caio": [], "davi": []}.items():
            assert await told(w, w.acme, user) == seen
        assert [each.value for each in await w.send()] == ["sent", "sent"]
        assert {each.to for each in w.mailer.sent} == {"ana@example.test", "bia@example.test"}
        assert all(f"{key.last_day:%d/%m/%Y}" in each.body and "/admin/sso" in each.body for each in w.mailer.sent)

        await tick(w, key.told_at(7) + timedelta(days=1))  # a day late
        assert len(await deliver(w, w.acme)) == 1
        assert await told(w, w.acme, "ana") == [notice, notice]

    in_world(tenants, scenario)


def test_two_schedulers_tell_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        key = await make(w, w.acme)
        looks = [identity.remind_of_scim_keys(w.api, w.acme, "keys", key.told_at(30)) for _ in range(4)]
        assert set(await asyncio.gather(*looks)) == {key.told_at(7)}
        assert len(await deliver(w, w.acme)) == 1

    in_world(tenants, scenario)


def test_a_revoked_key_is_told_of_no_more_and_makes_the_other_one_count(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(w: World) -> None:
        old, new = await make(w, w.acme), await make(w, w.acme, days=300)
        await w.change("UPDATE identity.api_keys SET created_at = now() - interval '2 days' WHERE id = :id", id=new.id)
        async with w.api.transaction(w.acme) as connection:
            await keys_table.record_use(connection, new.id)
        await tick(w, old.told_at(30))
        assert await deliver(w, w.acme) == []  # the directory uses the new one
        await keys.revoke_key(w.api, w.acme, new.id, actor=ADMIN)
        await tick(w, old.told_at(30) + timedelta(hours=1))
        assert len(await deliver(w, w.acme)) == 1
        await keys.revoke_key(w.api, w.acme, old.id, actor=ADMIN)
        await tick(w, old.told_at(7))
        assert await deliver(w, w.acme) == []
        async with w.api.engine.connect() as connection:
            left = await connection.execute(text("SELECT 1 FROM core.due_work WHERE kind = 'scim-key-reminder'"))
            assert left.first() is None

    in_world(tenants, scenario)


def test_a_tenant_reminds_only_its_own_admins(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await member(w, w.acme, "ana", "tenant-admin")
        await member(w, w.globex, "gil", "tenant-admin")
        key = await make(w, w.acme)
        # It does not see acme's key.
        assert await identity.remind_of_scim_keys(w.api, w.globex, "keys", key.told_at(30)) is None
        await tick(w, key.told_at(30))
        for tenant in (w.acme, w.globex):
            await deliver(w, tenant)
        assert len(await told(w, w.acme, "ana")) == 1
        assert await told(w, w.globex, "gil") == []

    in_world(tenants, scenario)


def test_an_event_and_a_notice_name_no_key(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await member(w, w.acme, "ana", "tenant-admin")
        key = await make(w, w.acme)
        await tick(w, key.told_at(30))
        [payload] = await deliver(w, w.acme)
        assert set(payload) == {"days_left"} and isinstance(payload["days_left"], int)
        await w.send()
        async with w.owner.engine.connect() as connection:
            rows = (await connection.execute(text("SELECT to_jsonb(n) FROM notifications.notices n"))).scalars().all()
        shown = json.dumps(rows) + "".join(each.subject + each.body for each in w.mailer.sent)
        assert rows and "directory-of-acme" not in shown and str(key.id) not in shown

    in_world(tenants, scenario)


def test_the_migration_enrols_the_keys_that_exist(
    migrated: str, tenants: list[TenantContext], connect: Callable[..., Any]
) -> None:
    slugs = ("with-key", "with-reader", "with-revoked", "with-ended")
    made = [asyncio.run(new_tenant(tenants, slug)).tenant_id for slug in slugs]
    command.downgrade(alembic_config(), "c3f81d6a9e27")
    kinds = (
        ("scim.provision", "NULL", "now() + interval '9 days'"),
        ("data.read", "NULL", "now() + interval '9 days'"),
        ("scim.provision", "now()", "now() + interval '9 days'"),
        ("scim.provision", "NULL", "now() - interval '1 day'"),
    )

    async def owner(*statements: str) -> list[Any]:
        connection = await connect(OWNER, migrated)
        try:
            return [await connection.fetch(statement) for statement in statements]
        finally:
            await connection.close()

    asyncio.run(
        owner(
            "ALTER TABLE identity.api_keys NO FORCE ROW LEVEL SECURITY",
            *(
                "INSERT INTO identity.api_keys (tenant_id, id, name, secret_sha256, permissions, created_by, "  # noqa: S608
                f"created_at, revoked_at, expires_at) VALUES ('{tenant}', '{uuid4()}', 'x', sha256('synthetic'), "
                f"ARRAY['{permission}'], 'x', now() - interval '20 days', {revoked}, {ends})"
                for tenant, (permission, revoked, ends) in zip(made, kinds, strict=True)
            ),
            "ALTER TABLE identity.api_keys FORCE ROW LEVEL SECURITY",
        )
    )
    command.upgrade(alembic_config(), "head")
    rows, forced = asyncio.run(
        owner(
            "SELECT tenant_id FROM core.due_work "
            "WHERE kind = 'scim-key-reminder' AND item_id = 'keys' AND due_at <= now()",
            "SELECT relforcerowsecurity FROM pg_class WHERE oid = 'identity.api_keys'::regclass",
        )
    )
    assert [UUID(str(row["tenant_id"])) for row in rows] == [made[0]]
    assert forced[0][0] is True
