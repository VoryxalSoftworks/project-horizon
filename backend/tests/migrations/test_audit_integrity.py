"""The audit log's sealed days (issue #213), on a migrated throwaway database and the local stack: each tenant's
day is chained from the previous day's digest into a locked object, writing an event waits for no other
transaction, and a check names the tenant, day and event of a change made with the table owner's credentials.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

import asyncpg
import pytest
from test_ingestion import new_tenant, runtime

from horizon.core.db_roles import AUDITOR, OWNER, WORKER
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.entrypoints import admin
from horizon.modules.audit.application.integrity import SealBlocked, check_period, seal_pending
from horizon.modules.audit.domain.chain import genesis
from horizon.modules.audit.domain.integrity import Finding, FindingKind
from horizon.modules.audit.infrastructure.digests import DigestStore

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
ONE_DAY = timedelta(days=1)


def after(day: date) -> datetime:
    """A moment when `day` is closed and may be sealed."""
    return datetime.combine(day + ONE_DAY, time(2), UTC)


async def as_owner(connect: Connect, database: str, tenant: TenantContext, *statements: str) -> None:
    """Statements of the table's owner, bound to the tenant: forced RLS holds the owner too."""
    connection = await connect(OWNER, database)
    try:
        async with connection.transaction():
            await connection.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant.tenant_id))
            for statement in statements:
                await connection.execute(statement)
    finally:
        await connection.close()


def insert(tenant: TenantContext, at: datetime, action: str = "upload.requested") -> tuple[UUID, str]:
    event_id = uuid7()
    columns = "tenant_id, id, occurred_at, actor_type, actor_id, action, target_type, target_id, details"
    values = f"'{tenant.tenant_id}', '{event_id}', '{at.isoformat()}', 'operator', 'test', '{action}', 'upload', 'u-1'"
    return event_id, f"INSERT INTO audit.events ({columns}) VALUES ({values}, '{{\"rows\": 1}}')"  # noqa: S608


async def created_on(tenant: TenantContext) -> date:
    async with runtime(AUDITOR) as (work, _):
        async with work.transaction(tenant) as connection:
            value = (await connection.exec_driver_sql("SELECT min(occurred_at) FROM audit.events")).scalar_one()
    assert value is not None
    return value.astimezone(UTC).date()


async def seal(tenant: TenantContext, now: datetime) -> tuple[date, ...]:
    async with runtime(AUDITOR) as (work, storage):
        return (await seal_pending(work, DigestStore(storage, lock_days=1), tenant, now=now)).sealed


async def check(tenant: TenantContext, start: date, end: date, now: datetime) -> list[Finding]:
    async with runtime(AUDITOR) as (work, storage):
        checked = await check_period(work, DigestStore(storage, lock_days=1), tenant, start, end, now=now)
    return list(checked.findings)


async def digest(tenant: TenantContext, day: date) -> dict[str, object]:
    async with runtime(AUDITOR) as (_, storage):
        stored = await DigestStore(storage, lock_days=1).read(tenant.tenant_id, day)
    assert stored is not None
    chain = stored.chain
    return {"previous": chain.previous, "digest": chain.digest, "ids": [e.event_id for e in chain.entries]}


def test_a_sealed_day_covers_every_event_and_the_previous_digest(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await created_on(acme)
        noon = datetime.combine(first, time(12), UTC)
        one, sql_one = insert(acme, noon)
        two, sql_two = insert(acme, noon + ONE_DAY)
        await as_owner(connect, migrated, acme, sql_one, sql_two)

        assert await seal(acme, after(first)) == (first,)
        day_one = await digest(acme, first)
        assert day_one["previous"] == genesis(acme.tenant_id)
        assert len(day_one["ids"]) == 2  # type: ignore[arg-type]
        assert one in day_one["ids"]  # type: ignore[operator]

        assert await seal(acme, after(first + ONE_DAY)) == (first + ONE_DAY,)
        day_two = await digest(acme, first + ONE_DAY)
        assert day_two["previous"] == day_one["digest"]
        assert day_two["ids"] == [two]
        assert await seal(acme, after(first + ONE_DAY)) == ()  # a sealed day is never sealed again

    asyncio.run(scenario())


def test_missed_days_are_sealed_in_order(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await created_on(acme)
        assert await seal(acme, after(first + 2 * ONE_DAY)) == (first, first + ONE_DAY, first + 2 * ONE_DAY)
        days = [await digest(acme, first + n * ONE_DAY) for n in range(3)]
        assert days[1]["previous"] == days[0]["digest"]
        assert days[2]["previous"] == days[1]["digest"]
        assert days[1]["ids"] == days[2]["ids"] == []

    asyncio.run(scenario())


def test_the_seal_reads_one_tenant_only(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        beta = await new_tenant(tenants, "beta")
        first = await created_on(acme)
        await seal(acme, after(first))
        assert len((await digest(acme, first))["ids"]) == 1  # type: ignore[arg-type]
        assert await check(beta, first, first, after(first)) == [Finding(beta.tenant_id, first, FindingKind.NO_DIGEST)]

    asyncio.run(scenario())


def test_writing_an_event_does_not_wait_for_another_transaction(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        now = datetime.now(UTC)
        first, second = await connect(WORKER, migrated), await connect(WORKER, migrated)
        try:
            open_one = first.transaction()
            await open_one.start()
            await first.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
            await first.execute(insert(acme, now)[1])
            async with second.transaction():  # the first is still open, holding its insert
                await second.execute("SET LOCAL lock_timeout = '50ms'")
                await second.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
                await second.execute(insert(acme, now)[1])
            await open_one.commit()
        finally:
            await first.close()
            await second.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("kind", "alter"),
    [
        (FindingKind.CHANGED, "UPDATE audit.events SET details = '{\"rows\": 2}' WHERE id = '{id}'"),
        (FindingKind.MISSING, "DELETE FROM audit.events WHERE id = '{id}'"),
    ],
)
def test_a_changed_or_missing_event_is_named(
    migrated: str, tenants: list[TenantContext], connect: Connect, kind: FindingKind, alter: str
) -> None:
    async def scenario() -> list[Finding]:
        acme = await new_tenant(tenants, "acme")
        first = await created_on(acme)
        event_id, sql = insert(acme, datetime.combine(first, time(12), UTC))
        await as_owner(connect, migrated, acme, sql)
        await seal(acme, after(first))
        assert await check(acme, first, first, after(first)) == []
        await as_owner(connect, migrated, acme, alter.replace("{id}", str(event_id)))
        found = await check(acme, first, first, after(first))
        assert found == [Finding(acme.tenant_id, first, kind, event_id)]
        return found

    asyncio.run(scenario())


def test_an_added_event_is_named(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await created_on(acme)
        await seal(acme, after(first + ONE_DAY))
        event_id, sql = insert(acme, datetime.combine(first + ONE_DAY, time(9), UTC))  # into a sealed past day
        await as_owner(connect, migrated, acme, sql)
        assert await check(acme, first, first + ONE_DAY, after(first + ONE_DAY)) == [
            Finding(acme.tenant_id, first + ONE_DAY, FindingKind.ADDED, event_id)
        ]

    asyncio.run(scenario())


def test_a_day_without_a_digest_is_named(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await created_on(acme)
        await seal(acme, after(first))
        assert await check(acme, first, first + ONE_DAY, after(first + ONE_DAY)) == [
            Finding(acme.tenant_id, first + ONE_DAY, FindingKind.NO_DIGEST)
        ]

    asyncio.run(scenario())


def test_the_audit_worker_cannot_alter_the_log(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        connection = await connect(AUDITOR, migrated)
        try:
            for statement in (
                insert(acme, datetime.now(UTC))[1],
                "UPDATE audit.events SET actor_id = 'x'",
                "DELETE FROM audit.events",
                "TRUNCATE audit.events",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await connection.execute(statement)
        finally:
            await connection.close()

    asyncio.run(scenario())


def test_the_digest_holds_ids_and_hashes_only(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await created_on(acme)
        await seal(acme, after(first))
        async with runtime(AUDITOR) as (_, storage):
            (version,) = await storage.versions(f"audit/tenant={acme.tenant_id}/date={first.isoformat()}/digest.json")
            body = json.loads(
                await storage.get_version(
                    f"audit/tenant={acme.tenant_id}/date={first.isoformat()}/digest.json", version.version_id
                )
            )
        assert set(body) == {"format", "tenant", "day", "previous", "count", "digest", "events"}
        assert "tenant.created" not in json.dumps(body)

    asyncio.run(scenario())


def test_the_operator_commands_seal_and_name_a_finding(
    migrated: str, tenants: list[TenantContext], connect: Connect, capsys: pytest.CaptureFixture[str]
) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    past = datetime.now(UTC).date() - 3 * ONE_DAY  # closed: the commands seal and check as of now
    _, earliest = insert(acme, datetime.combine(past, time(12), UTC))
    asyncio.run(as_owner(connect, migrated, acme, earliest))

    assert admin.main(["audit-seal", "--tenant", str(acme.tenant_id)]) == 0
    assert admin.main(["audit-check", "--tenant", str(acme.tenant_id), "--from", past.isoformat()]) == 0
    event_id, added = insert(acme, datetime.combine(past + ONE_DAY, time(1), UTC))
    asyncio.run(as_owner(connect, migrated, acme, added))
    capsys.readouterr()

    assert admin.main(["audit-check", "--tenant", str(acme.tenant_id), "--from", past.isoformat()]) == 1
    assert capsys.readouterr().out.splitlines() == [f"{acme.tenant_id} {(past + ONE_DAY).isoformat()} added {event_id}"]


def test_a_check_from_mid_history_follows_the_previous_digest(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await created_on(acme)
        await seal(acme, after(first + 2 * ONE_DAY))
        assert await check(acme, first + ONE_DAY, first + 2 * ONE_DAY, after(first + 2 * ONE_DAY)) == []

    asyncio.run(scenario())


def test_deleting_the_first_days_events_is_still_named(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await created_on(acme)
        second, sql = insert(acme, datetime.combine(first + ONE_DAY, time(12), UTC))
        await as_owner(connect, migrated, acme, sql)
        await seal(acme, after(first + ONE_DAY))
        (created,) = (await digest(acme, first))["ids"]  # type: ignore[misc]
        await as_owner(connect, migrated, acme, f"DELETE FROM audit.events WHERE id = '{created}'")  # noqa: S608

        # The log now starts a day later; the first digest still anchors the tenant's first day.
        last = after(first + ONE_DAY)
        assert await check(acme, first, first + ONE_DAY, last) == [
            Finding(acme.tenant_id, first, FindingKind.MISSING, created)
        ]
        assert await check(acme, first + ONE_DAY, first + ONE_DAY, last) == []
        assert second in (await digest(acme, first + ONE_DAY))["ids"]  # type: ignore[operator]

    asyncio.run(scenario())


def test_concurrent_seals_write_each_day_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await created_on(acme)
        now = after(first + 2 * ONE_DAY)
        runs = await asyncio.gather(seal(acme, now), seal(acme, now), seal(acme, now))
        assert sorted(day for run in runs for day in run) == [first, first + ONE_DAY, first + 2 * ONE_DAY]
        assert await check(acme, first, first + 2 * ONE_DAY, now) == []

    asyncio.run(scenario())


def test_an_object_that_is_not_the_days_digest_is_a_broken_chain(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme, beta = await new_tenant(tenants, "acme"), await new_tenant(tenants, "beta")
        first = await created_on(acme)
        await seal(beta, after(first))
        async with runtime(AUDITOR) as (_, storage):
            until = datetime.now(UTC) + timedelta(minutes=2)
            beta_key = f"audit/tenant={beta.tenant_id}/date={first.isoformat()}/digest.json"
            (version,) = await storage.versions(beta_key)
            copied = await storage.get_version(beta_key, version.version_id)
            for day, body in ((first, copied), (first + ONE_DAY, b"not a digest")):  # beta's digest; garbage
                key = f"audit/tenant={acme.tenant_id}/date={day.isoformat()}/digest.json"
                await storage.put_locked(key, bytes(body), content_type="application/json", retain_until=until)

        last = after(first + ONE_DAY)
        assert await check(acme, first, first + ONE_DAY, last) == [
            Finding(acme.tenant_id, first, FindingKind.CHAIN),
            Finding(acme.tenant_id, first + ONE_DAY, FindingKind.CHAIN),
        ]
        with pytest.raises(SealBlocked):
            await seal(acme, after(first + 2 * ONE_DAY))

    asyncio.run(scenario())
