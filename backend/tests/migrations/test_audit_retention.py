"""Retention of the audit log (issue #464): a month goes whole, 5 years after it ended, and the integrity check accepts
that and nothing else. The log of a throwaway database gets months of the past. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

import asyncpg
import pytest
from alembic import command
from sqlalchemy.exc import DBAPIError
from temporalio.client import Client
from test_audit_integrity import Connect, as_owner, insert
from test_daily_audit import daily_run, with_audit_worker
from test_ingestion import ACTOR, new_tenant, runtime
from test_migrations import alembic_config

from horizon.core.db_roles import API, AUDITOR, OWNER, RUNTIME_ROLES, WORKER
from horizon.core.tenancy import TenantContext
from horizon.core.tenant_tables import tenant_isolation_statements
from horizon.core.unit_of_work import UnitOfWork
from horizon.entrypoints import admin
from horizon.modules.audit.application.integrity import CheckResult, check_period, last_closed_day, seal_pending
from horizon.modules.audit.application.retention import MonthDrop, drop_expired_month
from horizon.modules.audit.domain.chain import seal_day
from horizon.modules.audit.domain.integrity import Finding, FindingKind
from horizon.modules.audit.domain.schedule import kept_from
from horizon.modules.audit.infrastructure.digests import DigestStore
from horizon.modules.audit.infrastructure.events_table import read_between
from horizon.modules.tenancy.application.retention_hold import hold_retention, release_retention

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ONE_DAY = timedelta(days=1)
DROPPED = "SELECT month FROM audit.dropped_months ORDER BY month"
MONTHS = "SELECT partition_name FROM audit.event_months() WHERE until_at < '2026-12-31Z' ORDER BY until_at"


def now() -> datetime:
    return datetime.now(UTC)


def month(ago: int) -> date:
    """The first day of the month so many months before the last one that is due (0: the last one due)."""
    first = kept_from(now())
    number = first.year * 12 + first.month - 1 - (ago + 1)
    return date(number // 12, number % 12 + 1, 1)


def name(first: date) -> str:
    return f"events_{first.year}_{first.month:02d}"


async def with_months(connect: Connect, database: str, *ago: int) -> None:
    """Partitions for those months. The first one of the migration begins at its own month then, not at any time."""
    owner = await connect(OWNER, database)
    try:
        await owner.execute("ALTER TABLE audit.events DETACH PARTITION audit.events_2026_12")
        await owner.execute(
            "ALTER TABLE audit.events ATTACH PARTITION audit.events_2026_12 "
            "FOR VALUES FROM ('2026-12-01Z') TO ('2027-01-01Z')"
        )
        for one in ago:
            start, end = month(one), month(one - 1)
            await owner.execute(
                f"CREATE TABLE audit.{name(start)} PARTITION OF audit.events FOR VALUES FROM ('{start}Z') TO ('{end}Z')"
            )
            for statement in tenant_isolation_statements(name(start), schema="audit"):
                await owner.execute(statement)
    finally:
        await owner.close()


async def fetch(connect: Connect, database: str, query: str, role: str = OWNER) -> list[object]:
    connection = await connect(role, database)
    try:
        return [row[0] for row in await connection.fetch(query)]
    finally:
        await connection.close()


async def execute(connect: Connect, database: str, statement: str) -> None:
    owner = await connect(OWNER, database)
    try:
        await owner.execute(statement)
    finally:
        await owner.close()


async def drop(tenant: TenantContext) -> MonthDrop:
    async with runtime(AUDITOR) as (work, _):
        return await drop_expired_month(work, tenant, clock=now())


async def event_on(connect: Connect, database: str, tenant: TenantContext, day: date) -> UUID:
    event_id, sql = insert(tenant, datetime.combine(day, time(12), UTC))
    await as_owner(connect, database, tenant, sql)
    return event_id


async def seal_through(tenant: TenantContext, day: date) -> None:
    async with runtime(AUDITOR) as (work, storage):
        at = datetime.combine(day + ONE_DAY, time(2), UTC)
        await seal_pending(work, DigestStore(storage, lock_days=1), tenant, now=at)


async def check(tenant: TenantContext, start: date, end: date) -> CheckResult:
    async with runtime(AUDITOR) as (work, storage):
        return await check_period(work, DigestStore(storage, lock_days=1), tenant, start, end, now=now())


def test_a_month_goes_whole_once_it_is_five_years_old(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        await with_months(connect, migrated, 0, -1)  # ended 5 years ago this month, and a month less
        for tenant in (acme, globex):
            await event_on(connect, migrated, tenant, month(0))

        assert await drop(globex) == MonthDrop("dropped", month(0))

        assert await fetch(connect, migrated, MONTHS) == [name(month(-1))]
        assert await fetch(connect, migrated, DROPPED) == [month(0)]
        assert await drop(acme) == MonthDrop("none", None)
        with pytest.raises(asyncpg.CheckViolationError, match="no partition"):  # nothing is dated back into it
            await event_on(connect, migrated, acme, month(0))

    asyncio.run(scenario())


def test_the_boundary_is_the_months_end_plus_five_years(migrated: str, connect: Connect) -> None:
    """The first real month, asked of the functions' own expression at the instants around its boundary."""

    async def scenario() -> list[object]:
        return await fetch(
            connect,
            migrated,
            "SELECT m.until_at + interval '5 years' <= at FROM audit.event_months() m, "
            "unnest(ARRAY['2031-12-31 23:59:59Z', '2032-01-01Z']::timestamptz[]) at "
            "WHERE m.partition_name = 'events_2026_12' ORDER BY at",
        )

    assert asyncio.run(scenario()) == [False, True]
    assert kept_from(datetime(2031, 12, 31, 23, 59, tzinfo=UTC)) == date(2026, 12, 1)
    assert kept_from(datetime(2032, 1, 1, tzinfo=UTC)) == date(2027, 1, 1)
    assert kept_from(datetime(2032, 2, 29, tzinfo=UTC)) == date(2027, 2, 1)


def test_the_check_accepts_a_dropped_month(
    migrated: str, tenants: list[TenantContext], connect: Connect, capsys: pytest.CaptureFixture[str]
) -> None:
    old, kept = month(0), month(-1)
    last = kept + 2 * ONE_DAY

    async def before() -> TenantContext:
        acme = await new_tenant(tenants, "acme")
        await with_months(connect, migrated, 0, -1)
        await event_on(connect, migrated, acme, kept - ONE_DAY)
        await event_on(connect, migrated, acme, kept)
        await seal_through(acme, last)
        assert await check(acme, old, last) == CheckResult((), ())  # still there: compared as any other
        assert (await drop(acme)).month == old
        # The first day kept follows the digest of the last one dropped; from the middle too.
        assert await check(acme, old, last) == CheckResult((), (old,))
        assert await check(acme, kept, last) == CheckResult((), ())
        return acme

    acme = asyncio.run(before())
    period = ["--from", old.isoformat(), "--to", last.isoformat()]
    capsys.readouterr()
    assert admin.main(["audit-check", "--tenant", str(acme.tenant_id), *period]) == 0
    said = capsys.readouterr()
    assert said.out == ""
    assert said.err.strip() == f"{acme.tenant_id} {old:%Y-%m} not checked: dropped, more than 5 years old"


def test_a_change_in_the_first_kept_month_is_still_named(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme, kept = await new_tenant(tenants, "acme"), month(-1)
        await with_months(connect, migrated, 0, -1)
        await event_on(connect, migrated, acme, kept - ONE_DAY)
        event_id = await event_on(connect, migrated, acme, kept)
        await seal_through(acme, kept)
        await drop(acme)
        await as_owner(connect, migrated, acme, f"DELETE FROM audit.events WHERE id = '{event_id}'")  # noqa: S608
        found = await check(acme, month(0), kept)
        assert found.findings == (Finding(acme.tenant_id, kept, FindingKind.MISSING, event_id),)

    asyncio.run(scenario())


def test_a_month_dropped_early_is_missing(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme, young = await new_tenant(tenants, "acme"), month(-1)
        await with_months(connect, migrated, -1)
        event_id = await event_on(connect, migrated, acme, young)
        await seal_through(acme, young)
        await execute(connect, migrated, f"DROP TABLE audit.{name(young)}")
        missing = CheckResult((Finding(acme.tenant_id, young, FindingKind.MISSING, event_id),), ())
        assert await check(acme, young, young) == missing
        # A record that says it was dropped as it should changes nothing.
        await execute(connect, migrated, f"INSERT INTO audit.dropped_months (month) VALUES ('{young}')")  # noqa: S608
        assert await check(acme, young, young) == missing

    asyncio.run(scenario())


def test_events_deleted_from_an_old_month_still_there_are_missing(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme, old = await new_tenant(tenants, "acme"), month(3)
        await with_months(connect, migrated, 3)
        event_id = await event_on(connect, migrated, acme, old)
        await seal_through(acme, old)
        await as_owner(connect, migrated, acme, f"DELETE FROM audit.events WHERE id = '{event_id}'")  # noqa: S608
        found = await check(acme, old, old)
        assert found == CheckResult((Finding(acme.tenant_id, old, FindingKind.MISSING, event_id),), ())

    asyncio.run(scenario())


def test_a_hold_of_any_tenant_keeps_every_month(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        await with_months(connect, migrated, 1, 0)
        async with runtime(API) as (work, _):
            await hold_retention(work, globex, "case-1", actor=ACTOR)
            assert await drop(acme) == MonthDrop("held", None)
            assert len(await fetch(connect, migrated, MONTHS)) == 2
            await release_retention(work, globex, actor=ACTOR)
        assert await fetch(connect, migrated, "SELECT mark FROM audit.month_holds") == []
        assert await drop(acme) == MonthDrop("dropped", month(1))

    asyncio.run(scenario())


def test_one_month_a_day_the_oldest_first(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await with_months(connect, migrated, 2, 1, 0)
        assert await drop(acme) == MonthDrop("dropped", month(2))
        assert await drop(acme) == MonthDrop("waiting", None)
        await execute(connect, migrated, "UPDATE audit.dropped_months SET dropped_at = now() - interval '1 day'")
        assert await drop(acme) == MonthDrop("dropped", month(1))
        assert await fetch(connect, migrated, MONTHS) == [name(month(0))]

    asyncio.run(scenario())


def test_two_drops_at_once_take_one_month(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await with_months(connect, migrated, 1, 0)
        done = await asyncio.gather(*(drop(acme) for _ in range(5)))
        assert sum(one.outcome == "dropped" for one in done) == 1
        assert {one.outcome for one in done} <= {"dropped", "busy", "waiting"}
        assert await fetch(connect, migrated, MONTHS) == [name(month(0))]

    asyncio.run(scenario())


def test_a_busy_log_is_left_for_the_next_day(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await with_months(connect, migrated, 0)
        writer = await connect(WORKER, migrated)
        try:
            transaction = writer.transaction()
            await transaction.start()
            await writer.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
            await writer.execute(insert(acme, now())[1])
            started = now()
            assert await drop(acme) == MonthDrop("busy", None)
            assert now() - started < timedelta(seconds=10)
            await transaction.commit()
        finally:
            await writer.close()
        assert await fetch(connect, migrated, DROPPED) == []
        assert await drop(acme) == MonthDrop("dropped", month(0))

    asyncio.run(scenario())


def test_a_hold_made_meanwhile(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    """A hold waits for a drop that runs, and a drop leaves the month while a hold is being made."""

    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        await with_months(connect, migrated, 1, 0)
        auditor, api = await connect(AUDITOR, migrated), await connect(API, migrated)
        try:
            dropping = auditor.transaction()
            await dropping.start()
            await auditor.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
            assert await auditor.fetchval("SELECT outcome FROM audit.drop_expired_month(now())") == "dropped"

            holding = api.transaction()
            await holding.start()
            await api.execute("SELECT set_config('app.tenant_id', $1, true)", str(globex.tenant_id))
            sql = "INSERT INTO tenancy.retention_holds (tenant_id, reference) VALUES ($1, 'case-1')"
            waiting = asyncio.create_task(api.execute(sql, globex.tenant_id))
            await asyncio.sleep(0.5)
            assert not waiting.done()
            await dropping.commit()
            await asyncio.wait_for(waiting, 5)

            assert await drop(acme) == MonthDrop("busy", None)  # the hold is not committed yet
            await holding.commit()
            assert await drop(acme) == MonthDrop("held", None)
        finally:
            await auditor.close()
            await api.close()

    asyncio.run(scenario())


def test_the_clocks_must_agree(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await with_months(connect, migrated, 0)
        async with runtime(AUDITOR) as (work, _):
            for clock in (now() - 2 * ONE_DAY, now() + 2 * ONE_DAY):
                with pytest.raises(DBAPIError, match="clocks of the caller and the database differ"):
                    await drop_expired_month(work, acme, clock=clock)
        assert len(await fetch(connect, migrated, MONTHS)) == 1

    asyncio.run(scenario())


def test_only_the_audit_worker_may_drop_and_only_for_a_tenant(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        for role in RUNTIME_ROLES:
            connection = await connect(role, migrated)
            try:
                with pytest.raises(asyncpg.InsufficientPrivilegeError) as refused:
                    await connection.execute("SELECT * FROM audit.drop_expired_month(now())")
                assert ("no tenant is bound" in str(refused.value)) == (role == AUDITOR), role
            finally:
                await connection.close()

    asyncio.run(scenario())


def test_the_months_ahead_and_the_open_end(migrated: str, connect: Connect) -> None:
    async def scenario() -> tuple[list[object], list[object], list[object]]:
        gaps = (
            "SELECT partition_name FROM (SELECT partition_name, from_at, lag(until_at) OVER (ORDER BY until_at) AS "
            "before, row_number() OVER (ORDER BY until_at) AS n FROM audit.event_months()) m "
            "WHERE n > 1 AND from_at IS DISTINCT FROM before"
        )
        return (
            await fetch(connect, migrated, gaps),
            await fetch(connect, migrated, "SELECT partition_name FROM audit.event_months() WHERE until_at IS NULL"),
            await fetch(connect, migrated, "SELECT count(*) FROM audit.event_months()", AUDITOR),
        )

    gaps, open_end, count = asyncio.run(scenario())
    assert (gaps, open_end, count) == ([], ["events_2036_12"], [121])


def test_the_last_closed_day_is_never_past_retention() -> None:
    at = now()
    assert last_closed_day(at) > kept_from(at)


def test_the_daily_audit_drops_the_month(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(api: UnitOfWork, client: Client, digests: DigestStore, acme: TenantContext) -> None:
        await with_months(connect, migrated, 0)
        assert await daily_run(api, client, acme, date(2026, 12, 17)) == 0
        assert await fetch(connect, migrated, DROPPED) == [month(0)]

    with_audit_worker(tenants, scenario)


def test_the_migration_takes_over_the_holds_there_are(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    config = alembic_config()

    async def hold() -> TenantContext:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, _):
            await hold_retention(work, acme, "case-1", actor=ACTOR)
        return acme

    command.downgrade(config, "4c7e2a9d5b13")
    acme = asyncio.run(hold())
    command.upgrade(config, "head")

    async def scenario() -> None:
        await with_months(connect, migrated, 0)
        assert await drop(acme) == MonthDrop("held", None)
        async with runtime(API) as (work, _):
            await release_retention(work, acme, actor=ACTOR)
        assert await drop(acme) == MonthDrop("dropped", month(0))

    asyncio.run(scenario())


@pytest.mark.parametrize("lost", ["an event", "a month"])
def test_a_downgrade_that_would_lose_something_is_refused(
    migrated: str, tenants: list[TenantContext], connect: Connect, lost: str
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        if lost == "an event":
            await event_on(connect, migrated, acme, date(2032, 3, 1))
        else:
            await with_months(connect, migrated, 0)
            await drop(acme)

    asyncio.run(scenario())
    with pytest.raises(DBAPIError, match="months that a downgrade would lose"):
        command.downgrade(alembic_config(), "4c7e2a9d5b13")


def test_a_first_digest_that_does_not_start_at_genesis_is_named_past_five_years(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme, old = await new_tenant(tenants, "acme"), month(3)
        await with_months(connect, migrated, 3)
        event_id, sql = insert(acme, datetime.combine(old, time(12), UTC))
        await as_owner(connect, migrated, acme, sql)
        async with runtime(AUDITOR) as (work, storage):
            async with work.transaction(acme) as connection:
                events = await read_between(
                    connection, datetime.combine(old, time(), UTC), datetime.combine(old + ONE_DAY, time(), UTC)
                )
            await DigestStore(storage, lock_days=1).write(seal_day(acme.tenant_id, old, bytes(32), events))
        assert [event.id for event in events] == [event_id]
        assert (await check(acme, old, old)).findings == (Finding(acme.tenant_id, old, FindingKind.CHAIN),)

    asyncio.run(scenario())


def test_an_old_month_whose_digests_expired_is_never_silent(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme, old = await new_tenant(tenants, "acme"), month(15)  # over 6 years: only a hold can keep it
        await with_months(connect, migrated, 15)
        assert await check(acme, old, old) == CheckResult((), (), (old,))
        await event_on(connect, migrated, acme, old)
        assert await check(acme, old, old) == CheckResult((Finding(acme.tenant_id, old, FindingKind.NO_DIGEST),), ())

    asyncio.run(scenario())


def test_a_transaction_that_may_not_see_a_hold_is_refused(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await with_months(connect, migrated, 0)
        calls = {AUDITOR: "audit.drop_expired_month(now())", WORKER: "billing.expire_usage(now())"}
        for role, call in calls.items():
            connection = await connect(role, migrated)
            try:
                for isolation in ("repeatable_read", "serializable"):
                    with pytest.raises(asyncpg.PostgresError, match="must be read committed"):
                        async with connection.transaction(isolation=isolation):  # type: ignore[arg-type]
                            await connection.execute(
                                "SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id)
                            )
                            await connection.execute(f"SELECT * FROM {call}")  # noqa: S608
            finally:
                await connection.close()
        assert len(await fetch(connect, migrated, MONTHS)) == 1

    asyncio.run(scenario())
