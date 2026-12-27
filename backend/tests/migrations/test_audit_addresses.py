"""The address and the browser of an event go 6 months after it (issue #498), and the integrity check still proves the
rest: on a migrated throwaway database and the local stack's audit bucket. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from test_audit_integrity import Connect, as_owner
from test_ingestion import new_tenant, runtime

from horizon.core.db_roles import API, AUDITOR, OWNER, WORKER
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Actor, record
from horizon.modules.audit.domain.address import covered_proof, proof_holds
from horizon.modules.audit.domain.event import ActorType, Event, HashFormat
from horizon.modules.audit.infrastructure.events_table import read_between

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ONE_DAY = timedelta(days=1)
IP, BROWSER = "192.0.2.77", "Mozilla/5.0 (Synthetic)"
COLUMNS = "tenant_id, id, occurred_at, actor_type, actor_id, action, target_type, target_id, details"
COLUMNS += ", request_id, trace_id, ip, user_agent"


def now() -> datetime:
    return datetime.now(UTC)


def visit(tenant: TenantContext, at: datetime, ip: str | None = IP, browser: str | None = BROWSER) -> tuple[UUID, str]:
    """An event of a user, with where it came from: its id and its insert."""
    event_id = uuid7()
    values = f"'{tenant.tenant_id}', '{event_id}', '{at.isoformat()}', 'user', 'u-1', 'upload.requested', 'upload'"
    values += f", 'up-1', '{{\"rows\": 1}}', 'req-{event_id.hex}', '{event_id.hex}'"
    values += "".join(", NULL" if value is None else f", '{value}'" for value in (ip, browser))
    return event_id, f"INSERT INTO audit.events ({COLUMNS}) VALUES ({values})"  # noqa: S608


async def visited(connect: Connect, database: str, tenant: TenantContext, *times: datetime) -> list[UUID]:
    rows = [visit(tenant, at) for at in times]
    await as_owner(connect, database, tenant, *(statement for _, statement in rows))
    return [event_id for event_id, _ in rows]


async def events_of(tenant: TenantContext) -> dict[UUID, Event]:
    async with runtime(AUDITOR) as (work, _), work.transaction(tenant) as connection:
        found = await read_between(connection, datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))
    return {event.id: event for event in found}


def test_no_writer_chooses_the_salt(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, _), work.transaction(acme) as connection:
            actor = Actor.user("u-1", host=IP, user_agent=BROWSER)
            await record(connection, acme.tenant_id, actor, "upload.requested", target=("upload", "up-1"))
        worker = await connect(WORKER, migrated)
        try:
            async with worker.transaction():
                await worker.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
                given = visit(acme, now())[1].replace(
                    "user_agent)", "user_agent, address_salt, address_proof, hash_format)"
                )
                await worker.execute(given.removesuffix(")") + ", '\\x00', '\\x00', 1)")
        finally:
            await worker.close()

        events = [event for event in (await events_of(acme)).values() if event.ip is not None]
        assert len(events) == 2 and len({event.address_salt for event in events}) == 2
        for event in events:
            assert event.address_salt is not None and len(event.address_salt) == 32
            assert event.hash_format is HashFormat.PROOF and proof_holds(event)
        [created] = [event for event in (await events_of(acme)).values() if event.ip is None]
        assert created.address_salt is created.address_proof is None and not created.address_cleared

    asyncio.run(scenario())


def test_the_database_and_the_check_compute_the_same_proof(migrated: str, connect: Connect) -> None:
    addresses = (None, "192.0.2.1", "10.1.2.0/24", "2001:db8::1", "::ffff:192.0.2.1", "::", "2001:db8::/32")
    browsers = (None, "", "Navegador é/1.0 🙂", "x" * 256)

    async def scenario() -> None:
        owner = await connect(OWNER, migrated)
        try:
            for form in HashFormat:
                for ip in addresses:
                    for browser in browsers:
                        salt, ids = bytes(range(32)), ("req-1", None)
                        proof = await owner.fetchval(
                            "SELECT audit.address_proof($1::smallint, $2, $3::text::inet, $4, $5, $6)",
                            *(form.value, salt, ip, browser, *ids),
                        )
                        event = Event(
                            id=UUID(int=1),
                            occurred_at=now(),
                            actor_type=ActorType.USER,
                            actor_id="u",
                            action="a.b",
                            target_type="t",
                            target_id="t",
                            request_id=ids[0],
                            trace_id=ids[1],
                            ip=ip,
                            user_agent=browser,
                            address_salt=salt,
                            hash_format=form,
                        )
                        assert covered_proof(event) == proof, (form, ip, browser)
        finally:
            await owner.close()

    asyncio.run(scenario())
