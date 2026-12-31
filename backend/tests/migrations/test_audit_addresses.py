"""The address and the browser of an event go 6 months after it (issue #498), and the integrity check still proves the
rest: on a migrated throwaway database and the local stack's audit bucket. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
from calendar import monthrange
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from itertools import product
from typing import Any
from uuid import UUID

import asyncpg
import pytest
from alembic import command
from sqlalchemy.exc import DBAPIError
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ApplicationError
from test_audit_integrity import Connect, as_owner, check, seal
from test_daily_audit import Measured, daily_run, with_audit_worker
from test_ingestion import ACTOR, new_tenant, runtime
from test_migrations import alembic_config

from horizon.core.db_roles import API, AUDITOR, OWNER, RUNTIME_ROLES, WORKER
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.audit.application.integrity import SealBlocked
from horizon.modules.audit.application.retention import AddressClearing, clear_addresses
from horizon.modules.audit.domain.address import ADDRESS_MONTHS, address_due, covered_proof, last_look, proof_holds
from horizon.modules.audit.domain.chain import DayChain, DigestFormat, event_hash, genesis, reseal_day, seal_day
from horizon.modules.audit.domain.event import ActorType, Event, HashFormat
from horizon.modules.audit.domain.integrity import Finding, FindingKind
from horizon.modules.audit.infrastructure.digests import DigestStore
from horizon.modules.audit.infrastructure.events_table import read_between
from horizon.modules.tenancy.application.retention_hold import hold_retention, release_retention

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ONE_DAY = timedelta(days=1)
IP, BROWSER = "192.0.2.77", "Mozilla/5.0 (Synthetic)"
COLUMNS = "tenant_id, id, occurred_at, actor_type, actor_id, action, target_type, target_id, details"
COLUMNS += ", request_id, trace_id, ip, user_agent"


def now() -> datetime:
    return datetime.now(UTC)


def six_months_before(moment: datetime) -> datetime:
    """The newest time whose address may be gone at `moment`."""
    years, month = divmod(moment.month - 1 - ADDRESS_MONTHS, 12)
    year, month = moment.year + years, month + 1
    return moment.replace(year=year, month=month, day=min(moment.day, monthrange(year, month)[1]))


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


async def clear(tenant: TenantContext, **limits: int) -> AddressClearing:
    async with runtime(AUDITOR) as (work, _):
        return await clear_addresses(work, tenant, clock=now(), **limits)


def cleared(events: int) -> AddressClearing:
    return AddressClearing(events, held=False, more=False)


async def with_addresses(tenant: TenantContext) -> set[UUID]:
    return {event.id for event in (await events_of(tenant)).values() if event.ip is not None}


def due_day(days: int = 2) -> datetime:
    """Noon of a day whose events were due `days` ago, or more."""
    return datetime.combine((six_months_before(now()) - days * ONE_DAY).date(), time(12), UTC)


async def as_before(connect: Connect, database: str, tenant: TenantContext) -> None:
    """Make the tenant's events those of before issue #498, as its migration leaves them."""
    proof = "audit.address_proof(1::smallint, address_salt, ip, user_agent, request_id, trace_id)"
    await as_owner(
        connect,
        database,
        tenant,
        "UPDATE audit.events SET hash_format = 1, "  # noqa: S608 - the text above
        f"address_proof = CASE WHEN address_salt IS NOT NULL THEN {proof} END",
    )


async def sealed_before(tenant: TenantContext, first: date, last: date) -> list[DayChain]:
    """Seal those days in the first format, as the code before issue #498 did."""
    events, previous, chains, day = (await events_of(tenant)).values(), genesis(tenant.tenant_id), [], first
    async with runtime(AUDITOR) as (_, storage):
        while day <= last:
            of_day = [event for event in events if event.occurred_at.astimezone(UTC).date() == day]
            chain = seal_day(tenant.tenant_id, day, previous, of_day, DigestFormat.PLAIN)
            assert await DigestStore(storage, lock_days=1).write(chain)
            chains.append(chain)
            previous, day = chain.digest, day + ONE_DAY
    return chains


async def sealed_again(tenant: TenantContext, day: date) -> DayChain | None:
    async with runtime(AUDITOR) as (_, storage):
        stored = await DigestStore(storage, lock_days=1).read(tenant.tenant_id, day)
    assert stored is not None
    return None if stored.again is None else stored.again.chain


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


def test_the_address_goes_six_months_after_the_event_and_not_before(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        edge = six_months_before(now())
        old, due, soon, _ = await visited(
            connect, migrated, acme, edge - 90 * ONE_DAY, edge, edge + timedelta(minutes=5), now()
        )
        await visited(connect, migrated, globex, edge - ONE_DAY)
        before = await events_of(acme)

        assert await clear(acme) == cleared(2)

        after = await events_of(acme)
        for event_id in (old, due):
            event = after[event_id]
            assert event.ip is event.user_agent is event.address_salt is None and event.address_cleared
            assert event_hash(acme.tenant_id, event) == event_hash(acme.tenant_id, before[event_id])
            assert event.request_id == before[event_id].request_id  # only an old event loses it
        assert after[soon] == before[soon] and len(await with_addresses(acme)) == 2
        assert len(await with_addresses(globex)) == 1  # each tenant's own run
        assert await clear(acme) == cleared(0)

    asyncio.run(scenario())


def test_the_two_calendars_agree_and_nothing_is_early(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute("SET timezone = 'UTC'")
            assert await owner.fetchval(
                "SELECT audit.address_retention() = make_interval(months => $1)", ADDRESS_MONTHS
            )
            rows = await owner.fetch(
                "SELECT t AS moment, t + audit.address_retention() AS due, t - audit.address_retention() AS cut "
                "FROM generate_series('2027-01-01 23:59:59.5Z'::timestamptz, '2029-01-01Z', '1 day') t"
            )
        finally:
            await owner.close()
        for row in rows:  # with ends of months, and the leap year 2028
            assert address_due(row["moment"]) == row["due"]
            assert address_due(row["cut"]) <= row["moment"]

    asyncio.run(scenario())


def test_every_event_is_looked_at_again_before_it_is_due() -> None:
    start = datetime(2027, 1, 1, 1, 15, tzinfo=UTC)
    looks = [last_look(start + n * ONE_DAY) for n in range(800)]
    for n in range(500):
        day = (start + n * ONE_DAY).date()
        gone_at = address_due(datetime.combine(day, time(), UTC))  # the day's first event
        seen = [
            start + k * ONE_DAY
            for k, (first, last) in enumerate(looks)
            if first <= day <= last and start + k * ONE_DAY < gone_at
        ]
        if gone_at < start + 799 * ONE_DAY and gone_at > start + 10 * ONE_DAY:
            assert len(seen) >= 3, day  # more than one run may be missed


def test_a_hold_keeps_the_addresses_of_its_tenant_only_and_a_release_lets_the_overdue_go(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        for tenant in (acme, globex):
            await visited(connect, migrated, tenant, due_day())
        async with runtime(API) as (api, _):
            await hold_retention(api, acme, "CASE-1", actor=ACTOR)
            assert await clear(acme) == AddressClearing(0, held=True, more=False)
            assert await clear(globex) == cleared(1)
            assert len(await with_addresses(acme)) == 1
            await release_retention(api, acme, actor=ACTOR)
        assert await clear(acme) == cleared(1)

    asyncio.run(scenario())


@pytest.mark.parametrize("committed", [True, False])
def test_a_hold_made_meanwhile(migrated: str, tenants: list[TenantContext], connect: Connect, committed: bool) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await visited(connect, migrated, acme, due_day())
        api = await connect(API, migrated)
        try:
            hold = api.transaction()
            await hold.start()
            await api.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
            await api.execute(
                "INSERT INTO tenancy.retention_holds (tenant_id, reference) VALUES ($1, 'CASE-1')", acme.tenant_id
            )
            running = asyncio.create_task(clear(acme))
            await asyncio.sleep(0.5)
            assert not running.done()  # it waits for the hold to be made, or not
            await (hold.commit() if committed else hold.rollback())
            assert await running == (AddressClearing(0, held=True, more=False) if committed else cleared(1))
        finally:
            await api.close()

    asyncio.run(scenario())


def test_batches_have_an_end_and_two_passes_at_once_clear_each_event_once(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        ids = await visited(connect, migrated, acme, *(due_day() + n * timedelta(minutes=1) for n in range(7)))
        assert await clear(acme, batch=2, most=4) == AddressClearing(4, held=False, more=True)
        assert await with_addresses(acme) == set(ids[4:])  # the oldest went first
        done = await asyncio.gather(clear(acme, batch=2), clear(acme, batch=2))
        assert sum(one.cleared for one in done) == 3 and not any(one.more for one in done)

    asyncio.run(scenario())


def test_only_the_audit_worker_may_clear(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        owner = await connect(OWNER, migrated)
        try:
            allowed = await owner.fetch(
                "SELECT r.rolname FROM pg_roles r WHERE (r.rolname = ANY($1::text[])) AND "
                "has_function_privilege(r.oid, 'audit.clear_addresses(integer, timestamptz)', 'EXECUTE')",
                list(RUNTIME_ROLES),
            )
            assert [row["rolname"] for row in allowed] == [AUDITOR]
            for name in ("clear_addresses(integer, timestamptz)", "address_retention()", "prove_address()"):
                assert not await owner.fetchval(
                    "SELECT has_function_privilege('public', $1, 'EXECUTE')", f"audit.{name}"
                )
            changes = await owner.fetch(
                "SELECT r.rolname, c.relname FROM pg_roles r, pg_class c WHERE r.rolname = ANY($1::text[]) "
                "AND c.relnamespace = 'audit'::regnamespace AND c.relkind IN ('r', 'p') "
                "AND (has_table_privilege(r.oid, c.oid, 'UPDATE, DELETE, TRUNCATE') "
                "OR has_any_column_privilege(r.oid, c.oid, 'UPDATE'))",
                list(RUNTIME_ROLES),
            )
            assert changes == []
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("call", "message"),
    [
        ("clear_addresses(10, now() + interval '25 hours')", "clocks"),
        ("clear_addresses(10, now() - interval '25 hours')", "clocks"),
        ("clear_addresses(10, NULL)", "clocks"),
        ("clear_addresses(0, now())", "max_rows"),
        ("clear_addresses(NULL, now())", "max_rows"),
    ],
)
def test_the_clocks_must_agree(
    migrated: str, tenants: list[TenantContext], connect: Connect, call: str, message: str
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await visited(connect, migrated, acme, due_day())
        async with runtime(AUDITOR) as (work, _):
            with pytest.raises(DBAPIError, match=message):
                async with work.transaction(acme) as connection:
                    await connection.exec_driver_sql(f"SELECT audit.{call}")
        assert len(await with_addresses(acme)) == 1

    asyncio.run(scenario())


def test_the_earlier_clock_counts_and_a_tenant_must_be_bound(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        late = now() - timedelta(hours=20)
        event = six_months_before(now()) - timedelta(hours=1)
        # The 30th and the 31st can both be six months after the 30th: then the event is due by either clock.
        due_by_both = event <= six_months_before(late)
        await visited(connect, migrated, acme, event)
        async with runtime(AUDITOR) as (work, _):
            behind = await clear_addresses(work, acme, clock=late)
            ahead = await clear_addresses(work, acme, clock=now() + timedelta(hours=20))
            assert (behind, ahead) == ((cleared(1), cleared(0)) if due_by_both else (cleared(0), cleared(1)))
        auditor = await connect(AUDITOR, migrated)
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="no tenant is bound"):
                await auditor.execute("SELECT audit.clear_addresses(10, now())")
            async with auditor.transaction(isolation="repeatable_read"):
                await auditor.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
                with pytest.raises(asyncpg.PostgresError, match="read committed"):
                    await auditor.execute("SELECT audit.clear_addresses(10, now())")
        finally:
            await auditor.close()

    asyncio.run(scenario())


CHANGES = {
    "actor_type": "'system'",
    "actor_id": "'u-2'",
    "action": "'upload.completed'",
    "target_type": "'batch'",
    "target_id": "'up-2'",
    "details": "'{\"rows\": 2}'",
    "request_id": "'req-2'",
    "trace_id": "repeat('1', 32)",
    "address_proof": "sha256('x')",
    "hash_format": "1",
}


def test_a_cleared_event_still_proves_the_rest(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        noon = due_day()
        ids = await visited(
            connect, migrated, acme, *(noon + n * timedelta(minutes=1) for n in range(len(CHANGES) + 1))
        )
        day = noon.date()
        await seal(acme, noon + ONE_DAY)
        assert await check(acme, day, day, now()) == []
        assert await clear(acme) == cleared(len(ids))
        assert await check(acme, day, day, now()) == []

        for event_id, (column, value) in zip(ids, CHANGES.items(), strict=False):
            await as_owner(
                connect,
                migrated,
                acme,
                f"UPDATE audit.events SET {column} = {value} WHERE id = '{event_id}'",  # noqa: S608
            )
        found = await check(acme, day, day, now())
        assert found == [Finding(acme.tenant_id, day, FindingKind.CHANGED, event_id) for event_id in ids[:-1]]

    asyncio.run(scenario())


CLEAR_BY_HAND = "UPDATE audit.events SET ip = NULL, user_agent = NULL, address_salt = NULL WHERE id = '{id}'"


def test_cleared_early_or_in_part_or_with_a_false_proof_is_named(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        noon = datetime.combine((now() - 40 * ONE_DAY).date(), time(12), UTC)
        day = noon.date()
        early, part, false, _ = await visited(
            connect, migrated, acme, *(noon + n * timedelta(minutes=1) for n in range(4))
        )
        await seal(acme, noon + ONE_DAY)
        await as_owner(
            connect,
            migrated,
            acme,
            CLEAR_BY_HAND.replace("{id}", str(early)),
            f"UPDATE audit.events SET user_agent = NULL WHERE id = '{part}'",  # noqa: S608
            f"UPDATE audit.events SET address_proof = sha256('x') WHERE id = '{false}'",  # noqa: S608
        )
        assert set(await check(acme, day, day, now())) == {
            Finding(acme.tenant_id, day, FindingKind.CLEARED_EARLY, early),
            Finding(acme.tenant_id, day, FindingKind.CHANGED, part),
            Finding(acme.tenant_id, day, FindingKind.CHANGED, false),
        }
        assert Finding(acme.tenant_id, day, FindingKind.CLEARED_EARLY, early) not in await check(
            acme, day, day, address_due(noon) + timedelta(hours=1)
        )

    asyncio.run(scenario())


def test_a_half_cleared_month_has_no_finding(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        edge = six_months_before(now())
        times = [edge + n * timedelta(hours=7) for n in range(-6, 7) if n != 0]
        await visited(connect, migrated, acme, *times)
        await seal(acme, times[-1] + 2 * ONE_DAY)
        assert await clear(acme) == cleared(6)
        assert len(await with_addresses(acme)) == 6
        assert await check(acme, times[0].date(), times[-1].date(), now()) == []

    asyncio.run(scenario())


def test_the_daily_run_clears_after_it_looked(
    migrated: str, connect: Connect, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    measured = Measured(monkeypatch)

    async def scenario(api: UnitOfWork, client: Client, digests: DigestStore, acme: TenantContext) -> None:
        edge = six_months_before(now())
        gone, early, _ = await visited(
            connect, migrated, acme, edge - timedelta(hours=1), edge + 3 * ONE_DAY, edge + 4 * ONE_DAY
        )
        assert await daily_run(api, client, acme, date(2026, 12, 17)) == 0
        assert gone not in await with_addresses(acme) and len(await with_addresses(acme)) == 2
        assert measured.points("horizon.audit.clear.last_success")[str(acme.tenant_id)] > now().timestamp() - 120

        # By hand, 3 days before its time and long after the 35 days that are checked daily.
        await as_owner(connect, migrated, acme, CLEAR_BY_HAND.replace("{id}", str(early)))
        assert await daily_run(api, client, acme, date(2026, 12, 18)) == 1
        assert measured.points("horizon.audit.check.findings")["cleared-early"] == 1

    with_audit_worker(tenants, scenario)


def test_the_daily_run_clears_though_seal_and_check_fail(
    migrated: str, connect: Connect, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(api: UnitOfWork, client: Client, digests: DigestStore, acme: TenantContext) -> None:
        await visited(connect, migrated, acme, six_months_before(now()) - timedelta(hours=1))

        async def broken(*_: object, **__: object) -> None:
            raise SealBlocked("the digests are not to be read")

        monkeypatch.setattr("horizon.modules.audit.workflows.activities.seal_pending", broken)
        monkeypatch.setattr("horizon.modules.audit.workflows.activities.check_period", not_retried)
        with pytest.raises(WorkflowFailureError):
            await daily_run(api, client, acme, date(2026, 12, 17))
        assert await with_addresses(acme) == set()

    async def not_retried(*_: object, **__: object) -> None:
        raise ApplicationError("the check cannot run", non_retryable=True)

    with_audit_worker(tenants, scenario)


@pytest.mark.parametrize("form", HashFormat)
def test_what_stays_does_not_let_the_address_be_guessed(
    migrated: str, tenants: list[TenantContext], connect: Connect, form: HashFormat
) -> None:
    """Whoever has the log, every digest and the right browser tries each address of the network."""

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        noon = due_day()
        [event_id] = await visited(connect, migrated, acme, noon)
        hashes: set[bytes] = set()
        if form is HashFormat.PLAIN:
            await as_before(connect, migrated, acme)
            [first] = await sealed_before(acme, noon.date(), noon.date())
            hashes |= {entry.hash for entry in first.entries}
        await seal(acme, noon + 2 * ONE_DAY)
        original = (await events_of(acme))[event_id]
        hashes |= {event_hash(acme.tenant_id, original)}

        def guessed(event: Event) -> set[str]:
            found = set()
            for last, form_tried in product(range(256), DigestFormat):
                ip = f"192.0.2.{last}"
                tried = replace(event, ip=ip, user_agent=BROWSER)
                if (
                    event_hash(acme.tenant_id, tried, form_tried) in hashes
                    or covered_proof(tried) == event.address_proof
                ):
                    found.add(ip)
            return found

        assert guessed(original) == {IP}  # the attempt works while the salt, or the old event's ids, are there
        assert await clear(acme) == cleared(1)
        event = (await events_of(acme))[event_id]
        assert guessed(event) == set()
        if form is HashFormat.PLAIN:  # with both ids still there, the locked digest would give it away
            assert event.request_id is event.trace_id is None
            ids = {"request_id": original.request_id, "trace_id": original.trace_id}
            assert guessed(replace(event, **ids)) == {IP}  # type: ignore[arg-type]

    asyncio.run(scenario())


def test_old_days_are_sealed_again_once_and_go_on_into_the_new_ones(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        noon = due_day(6)
        one, changed, _, last = await visited(
            connect, migrated, acme, noon, noon + timedelta(minutes=1), noon + ONE_DAY, noon + 3 * ONE_DAY
        )
        await as_before(connect, migrated, acme)
        day = noon.date()
        old = await sealed_before(acme, day, day + 2 * ONE_DAY)
        await as_owner(connect, migrated, acme, f"UPDATE audit.events SET actor_id = 'x' WHERE id = '{changed}'")  # noqa: S608
        named = [Finding(acme.tenant_id, day, FindingKind.CHANGED, changed)]
        assert await check(acme, day, day + 2 * ONE_DAY, now()) == named

        assert await seal(acme, noon + 4 * ONE_DAY) == (day + 3 * ONE_DAY,)

        chains = [await sealed_again(acme, day + n * ONE_DAY) for n in range(3)]
        previous = genesis(acme.tenant_id)
        for first, chain in zip(old, chains, strict=True):
            assert chain is not None and (chain.previous, chain.replaces) == (previous, first.digest)
            previous = chain.digest
        assert chains[0] is not None and [entry.event_id for entry in chains[0].entries] == [one]
        assert await check(acme, day, day + 3 * ONE_DAY, now()) == named
        assert await seal(acme, noon + 5 * ONE_DAY) == (day + 4 * ONE_DAY,)
        assert [await sealed_again(acme, day + n * ONE_DAY) for n in range(3)] == chains

        assert await clear(acme) == cleared(4)
        after = await events_of(acme)
        assert after[one].address_cleared and after[one].request_id is after[one].trace_id is None
        assert after[last].address_cleared  # an old event that only the new format sealed
        assert await check(acme, day, day + 4 * ONE_DAY, now()) == named
        for column in ("target_id", "request_id"):
            await as_owner(connect, migrated, acme, f"UPDATE audit.events SET {column} = 'x' WHERE id = '{one}'")  # noqa: S608
        both = {*named, Finding(acme.tenant_id, day, FindingKind.CHANGED, one)}
        assert set(await check(acme, day, day + 4 * ONE_DAY, now())) == both

    asyncio.run(scenario())


def test_a_stop_during_the_second_seal(
    migrated: str, tenants: list[TenantContext], connect: Connect, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        noon = due_day(6)
        await visited(connect, migrated, acme, noon, noon + ONE_DAY)
        await as_before(connect, migrated, acme)
        day = noon.date()
        await sealed_before(acme, day, day + ONE_DAY)
        write, written = DigestStore.write, 0

        async def stops(self: DigestStore, chain: DayChain) -> bool:
            nonlocal written
            written += 1
            if written == 2:
                raise ConnectionError("stopped")
            return await write(self, chain)

        with monkeypatch.context() as patch:
            patch.setattr(DigestStore, "write", stops)
            with pytest.raises(ConnectionError):
                await seal(acme, noon + 3 * ONE_DAY)
        first = await sealed_again(acme, day)
        assert first is not None and await sealed_again(acme, day + ONE_DAY) is None
        assert await check(acme, day, day + ONE_DAY, now()) == []

        await asyncio.gather(seal(acme, noon + 3 * ONE_DAY), seal(acme, noon + 3 * ONE_DAY))  # and two at once
        assert await sealed_again(acme, day) == first
        second = await sealed_again(acme, day + ONE_DAY)
        assert second is not None and second.previous == first.digest
        assert await clear(acme) == cleared(2)
        assert await check(acme, day, day + 2 * ONE_DAY, now()) == []

    asyncio.run(scenario())


def test_a_second_seal_that_is_not_the_day_s_is_a_broken_chain(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        noon = due_day(6)
        await visited(connect, migrated, acme, noon)
        await as_before(connect, migrated, acme)
        day = noon.date()
        [first] = await sealed_before(acme, day, day)
        forged = reseal_day(replace(first, digest=bytes(32)), genesis(acme.tenant_id), [])
        async with runtime(AUDITOR) as (_, storage):
            assert await DigestStore(storage, lock_days=1).write(forged)
        assert set(await check(acme, day, day, now())) == {
            Finding(acme.tenant_id, day, FindingKind.CHAIN),
            *(Finding(acme.tenant_id, day, FindingKind.CHANGED, entry.event_id) for entry in first.entries),
        }

    asyncio.run(scenario())


@pytest.mark.parametrize("broken", ["digest.json", "reseal.json"])
def test_an_object_that_is_no_digest_does_not_cost_the_proof_of_the_other_days(
    migrated: str, tenants: list[TenantContext], connect: Connect, broken: str
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        noon = due_day(6)
        ids = await visited(connect, migrated, acme, *(noon + n * ONE_DAY for n in range(3)))
        # One event dated long before the first digest must not send the second seal through every day since.
        ancient, _ = await visited(connect, migrated, acme, datetime(1, 1, 2, tzinfo=UTC), noon + 3 * ONE_DAY)
        await as_before(connect, migrated, acme)
        day = noon.date()
        await sealed_before(acme, day, day + 2 * ONE_DAY)
        bad = day + 3 * ONE_DAY if broken == "digest.json" else day + ONE_DAY  # the newest digest, or a second seal
        async with runtime(AUDITOR) as (_, storage):
            await storage.put_locked(
                f"audit/tenant={acme.tenant_id}/date={bad.isoformat()}/{broken}",
                b"not a digest",
                content_type="application/json",
                retain_until=now() + ONE_DAY,
            )
        if broken == "digest.json":  # the new days wait, as ever
            with pytest.raises(SealBlocked):
                await asyncio.wait_for(seal(acme, noon + 5 * ONE_DAY), 30)
        else:
            assert await asyncio.wait_for(seal(acme, noon + 4 * ONE_DAY), 30) == (day + 3 * ONE_DAY,)

        await clear(acme)
        found = await check(acme, day, day + 3 * ONE_DAY, now())
        chain = Finding(acme.tenant_id, bad, FindingKind.CHAIN)
        lost = [] if broken == "digest.json" else [Finding(acme.tenant_id, bad, FindingKind.CHANGED, ids[1])]
        assert set(found) == {chain, *lost}
        assert ancient not in {finding.event_id for finding in found}

    asyncio.run(scenario())


def test_what_is_due_is_found_by_its_index(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await visited(connect, migrated, acme, *(due_day() - n * timedelta(minutes=1) for n in range(400)))
        await clear(acme, batch=390, most=390)
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute("ANALYZE audit.events")
            async with owner.transaction():
                await owner.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
                await owner.execute("SET LOCAL enable_seqscan = off")  # the table is small here
                plan = await owner.fetch(
                    "EXPLAIN SELECT occurred_at, id FROM audit.events WHERE tenant_id = $1 "
                    "AND address_salt IS NOT NULL AND occurred_at <= now() ORDER BY occurred_at, id LIMIT 5000",
                    acme.tenant_id,
                )
            settings = await owner.fetch(
                "SELECT c.reloptions FROM pg_class c JOIN pg_inherits i ON i.inhrelid = c.oid "
                "WHERE i.inhparent = 'audit.events'::regclass"
            )
        finally:
            await owner.close()
        # The partition's part of ix_events_address, as PostgreSQL names it. The primary key's ends in _pkey.
        assert "Scan using events_2026_12_tenant_id_occurred_at_id_idx on events_2026_12" in str(plan)
        vacuumed = {"autovacuum_vacuum_scale_factor=0", "autovacuum_vacuum_threshold=0"}
        assert len(settings) == 121 and all(set(row["reloptions"]) == vacuumed for row in settings)

    asyncio.run(scenario())


BEFORE = "9d3b6c1e8f47"


def test_the_migration_proves_the_events_there_are(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def fetch(query: str) -> list[Any]:
        owner = await connect(OWNER, migrated)
        try:
            return list(await owner.fetch(query))
        finally:
            await owner.close()

    async def before() -> TenantContext:
        acme = await new_tenant(tenants, "acme")
        await visited(connect, migrated, acme, due_day())
        return acme

    definitions = (
        "SELECT p.oid::regprocedure::text, regexp_replace(p.prosrc, '\\s+', ' ', 'g') FROM pg_proc p "
        "WHERE p.pronamespace IN ('audit'::regnamespace, 'tenancy'::regnamespace) ORDER BY 1"
    )
    acme = asyncio.run(before())
    command.downgrade(alembic_config(), BEFORE)
    old = asyncio.run(fetch(definitions))
    command.upgrade(alembic_config(), "head")

    async def after() -> None:
        [event] = [event for event in (await events_of(acme)).values() if event.ip is not None]
        assert event.hash_format is HashFormat.PLAIN and proof_holds(event)
        [created] = [event for event in (await events_of(acme)).values() if event.ip is None]
        assert created.hash_format is HashFormat.PLAIN and created.address_proof is None
        [new] = await visited(connect, migrated, acme, now())
        assert (await events_of(acme))[new].hash_format is HashFormat.PROOF

    asyncio.run(after())
    command.downgrade(alembic_config(), BEFORE)
    assert asyncio.run(fetch(definitions)) == old
    command.upgrade(alembic_config(), "head")
    assert asyncio.run(clear(acme)) == cleared(1)
    with pytest.raises(DBAPIError, match="look like tampering"):
        command.downgrade(alembic_config(), BEFORE)
