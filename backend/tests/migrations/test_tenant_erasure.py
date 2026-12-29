"""Erasing a closed tenant's rows (issue #462, ADR-0028), by direct SQL as the commands' role on a migrated throwaway
database: when it may begin, what goes, and that another tenant's rows are as they were. Run `make up` first."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

import asyncpg
import pytest
from erasure_support import Bound, Connect, closed, rows_of
from test_cross_tenant_storage import ACME, GLOBEX, populate

from horizon.core.db_roles import ADMIN, API, OFFBOARD, OWNER, RUNTIME_ROLES
from horizon.core.retention import KEPT_AFTER_ERASURE, POSTGRESQL, EnforcedBy

pytestmark = pytest.mark.integration
Scenario = Callable[[asyncpg.Connection, Bound], Awaitable[None]]
REFUSED = "TE001"


def on(connect: Connect, database: str, scenario: Scenario, tenant: UUID = ACME, role: str = OFFBOARD) -> None:
    async def main() -> None:
        admin, connection = await connect(ADMIN, database), await connect(role, database)
        try:
            await scenario(admin, Bound(connection, tenant))
        finally:
            await connection.close()
            await admin.close()

    asyncio.run(main())


async def two_tenants(admin: asyncpg.Connection) -> None:
    for tenant, slug in ((ACME, "acme"), (GLOBEX, "globex")):
        await admin.execute("INSERT INTO tenancy.tenants (id, slug, name) VALUES ($1, $2, $2)", tenant, slug)


async def refusal(work: Awaitable[object]) -> str:
    with pytest.raises(asyncpg.PostgresError) as refused:
        await work
    assert refused.value.sqlstate == REFUSED, refused.value
    return str(refused.value)


async def status(admin: asyncpg.Connection, tenant: UUID = ACME) -> str:
    return str(await admin.fetchval("SELECT status FROM tenancy.tenants WHERE id = $1", tenant))


def test_an_erasure_cannot_begin_before_the_date_the_database_set(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        closing = await closed(admin, ACME, "acme", days_ago=13)
        assert "waiting period ends at" in await refusal(offboard.begin(closing))
        assert "clocks" in await refusal(offboard.begin(closing, clock="now() + interval '2 days'"))
        for column in ("erase_after", "closed_at"):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await offboard.fetch(f"UPDATE tenancy.closings SET {column} = now() - interval '20 days'")  # noqa: S608
        for write in ("UPDATE tenancy.tenants SET status = 'erasing'", "DELETE FROM tenancy.erasures"):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await offboard.fetch(write)
        assert await status(admin) == "closing"
        assert "has not begun" in await refusal(offboard.erase())

        await offboard.begin(await closed(admin, ACME, "acme", days_ago=15))
        assert await status(admin) == "erasing"

    on(connect, migrated, scenario)


def test_every_identifier_must_be_the_closing_s(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        assert "not closed" in await refusal(offboard.begin(uuid4()))
        closing, other = await closed(admin, ACME, "acme"), await closed(admin, GLOBEX, "globex")
        assert "slug" in await refusal(offboard.begin(closing, slug="globex"))
        assert "closing" in await refusal(offboard.begin(other))
        assert "reference" in await refusal(offboard.begin(closing, reference="REQ-2"))
        assert "not counted" in await refusal(
            offboard.fetch("SELECT tenancy.begin_erasure($1, 'acme', 'REQ-1', '{}', now())", closing)
        )
        assert (await status(admin), await status(admin, GLOBEX)) == ("closing", "closing")
        await closed(admin, ACME, "acme")  # a new closing: the id of the one before is not enough
        assert "closing is not the one" in await refusal(offboard.begin(closing))

    on(connect, migrated, scenario)


def test_a_hold_refuses_the_start_and_stops_what_began(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        closing = await closed(admin, ACME, "acme")
        hold = "INSERT INTO tenancy.retention_holds (tenant_id, reference) VALUES ($1, 'CASE-1')"
        await admin.execute(hold, ACME)
        assert "on hold" in await refusal(offboard.begin(closing))
        await admin.execute("DELETE FROM tenancy.retention_holds")
        await offboard.begin(closing)
        await admin.execute(hold, ACME)
        for call in ("erase_rows(10, now())", "continue_erasure(true, now())", "end_erasure_look(now())"):
            assert "on hold" in await refusal(offboard.fetch(f"SELECT tenancy.{call}"))

    on(connect, migrated, scenario)


def test_nothing_reopens_or_restarts_an_erasure(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        await admin.execute(
            "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) VALUES ($1, 'daily-audit', 'log', now())",
            ACME,
        )
        closing = await closed(admin, ACME, "acme")
        await offboard.begin(closing)
        left = await admin.fetch("SELECT kind FROM core.due_work")
        assert [row["kind"] for row in left] == ["erased-records"]  # what clears the addresses of its log (#498)
        with pytest.raises(asyncpg.CheckViolationError):
            await offboard.fetch("UPDATE tenancy.closings SET reopened_at = now()")
        with pytest.raises(asyncpg.IntegrityConstraintViolationError):
            await offboard.fetch(
                "INSERT INTO tenancy.closings (tenant_id, id, reference) VALUES ($1, $2, 'REQ-9')", ACME, uuid4()
            )
        assert "has begun" in await refusal(offboard.begin(closing))

    on(connect, migrated, scenario)


def test_a_reopening_and_a_start_at_the_same_time_do_not_both_hold(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        closing = await closed(admin, ACME, "acme")
        other = await connect(OFFBOARD, migrated)
        try:
            async with other.transaction():
                await other.execute("SELECT set_config('app.tenant_id', $1, true)", str(ACME))
                await other.execute("UPDATE tenancy.closings SET reopened_at = now() WHERE id = $1", closing)
                begun = asyncio.create_task(offboard.begin(closing))
                await asyncio.sleep(0.3)
                assert not begun.done()  # it waits for the tenant's row
            assert "not closed" in await refusal(begun)
        finally:
            await other.close()
        assert await status(admin) == "active"

    on(connect, migrated, scenario)


def test_every_row_goes_but_the_kept_and_another_tenant_s_stay(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await populate(admin)
        # A table that a later migration adds, with nothing else done for it.
        owner = await connect(OWNER, migrated)
        await owner.execute(
            "CREATE TABLE forecasting.newest (tenant_id uuid NOT NULL, n int, PRIMARY KEY (tenant_id, n))"
        )
        await owner.close()
        for tenant in (ACME, GLOBEX):
            await admin.execute("INSERT INTO forecasting.newest SELECT $1, generate_series(1, 25)", tenant)
        # Rows that the runtime's own policies do not let go.
        await admin.execute("UPDATE core.outbox SET dispatched_at = NULL")
        await admin.execute("UPDATE platform.grant_runs SET expires_at = now() + interval '1 day'")
        closing = await closed(admin, ACME, "acme")
        await closed(admin, GLOBEX, "globex")
        mine, theirs = await rows_of(admin, ACME), await rows_of(admin, GLOBEX)
        assert all(mine[name] for name in mine if name not in ("tenancy.erasures", "tenancy.retention_holds"))

        await offboard.begin(closing)
        with pytest.raises(asyncpg.PostgresError, match="still has rows"):
            await offboard.fetch("SELECT tenancy.end_erasure_look(now())")
        gone = await offboard.erase(size=10)

        left = await rows_of(admin, ACME)
        assert {name for name, rows in left.items() if rows} == {
            *KEPT_AFTER_ERASURE,
            "tenancy.tenants",
        } - {"tenancy.retention_holds"}
        for name in KEPT_AFTER_ERASURE:
            if name not in ("tenancy.erasures", "core.due_work"):
                assert left[name] == mine[name], name
        erased = {name: len(rows) for name, rows in mine.items() if rows and not left[name]}
        assert len(left["core.due_work"]) == 1 and left["core.due_work"] != mine["core.due_work"]
        assert gone == erased
        assert await rows_of(admin, GLOBEX) == theirs
        held = await admin.fetchval("SELECT held -> 'postgresql' ->> 'forecasting.newest' FROM tenancy.erasures")
        assert held == "25"

    on(connect, migrated, scenario)


def test_a_look_that_finds_nothing_is_dated_and_a_leftover_undoes_it(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        await offboard.begin(await closed(admin, ACME, "acme"))
        [first] = await offboard.fetch("SELECT tenancy.end_erasure_look(now()) AS since")
        await offboard.fetch("SELECT tenancy.continue_erasure(false, now())")
        [again] = await offboard.fetch("SELECT tenancy.end_erasure_look(now()) AS since")
        assert first["since"] == again["since"] is not None

        await admin.execute("INSERT INTO billing.subscriptions (tenant_id, plan) VALUES ($1, 'essencial')", ACME)
        assert await offboard.erase() == {"billing.subscriptions": 1, "billing.plan_changes": 1}
        [record] = await offboard.fetch("SELECT * FROM tenancy.erasures")
        assert record["erased_at"] is None and record["found_at"] > first["since"]
        await offboard.fetch("SELECT tenancy.end_erasure_look(now())")
        await offboard.fetch("SELECT tenancy.continue_erasure(true, now())")  # found in another store
        [record] = await offboard.fetch("SELECT * FROM tenancy.erasures")
        assert record["erased_at"] is None

    on(connect, migrated, scenario)


def test_rows_that_reference_each_other_go_in_small_batches(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        owner = await connect(OWNER, migrated)
        await owner.execute(
            "CREATE TABLE planning.chain (tenant_id uuid, n int, previous int, PRIMARY KEY (tenant_id, n), "
            "FOREIGN KEY (tenant_id, previous) REFERENCES planning.chain (tenant_id, n))"
        )
        await owner.close()
        await admin.execute(
            "INSERT INTO planning.chain SELECT $1, n, nullif(n - 1, 0) FROM generate_series(1, 9) n", ACME
        )
        await offboard.begin(await closed(admin, ACME, "acme"))
        assert await offboard.erase(size=2) == {"planning.chain": 9}

    on(connect, migrated, scenario)


def test_a_row_written_behind_the_place_reached_goes_too(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        owner = await connect(OWNER, migrated)
        await owner.execute(
            "CREATE TABLE catalog.numbers (tenant_id uuid, at timestamptz, n text, PRIMARY KEY (tenant_id, at, n))"
        )
        await owner.close()
        add = (
            "INSERT INTO catalog.numbers SELECT $1, now() + n * interval '1 us', 'é' || n "
            "FROM generate_series($2::int, $3) n"
        )
        await admin.execute(add, ACME, 10, 40)
        await admin.execute(add, GLOBEX, 0, 40)
        await offboard.begin(await closed(admin, ACME, "acme"))
        for _ in range(2):
            await offboard.fetch("SELECT * FROM tenancy.erase_rows(10, now())")
        await admin.execute(add, ACME, 1, 5)  # sorted before every key deleted until now
        await admin.execute("INSERT INTO billing.subscriptions (tenant_id, plan) VALUES ($1, 'essencial')", ACME)
        assert await offboard.erase(size=10) == {"catalog.numbers": 16}  # 11 left and the 5
        with pytest.raises(asyncpg.PostgresError, match="billing.plan_changes still has rows"):
            await offboard.fetch("SELECT tenancy.end_erasure_look(now())")
        assert await offboard.erase() == {"billing.subscriptions": 1, "billing.plan_changes": 1}
        assert await admin.fetchval("SELECT count(*) FROM catalog.numbers") == 41

    on(connect, migrated, scenario)


def test_only_the_commands_role_may_and_only_as_it_should(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        granted = await admin.fetch(
            "SELECT p.oid::regprocedure::text AS name, "
            "ARRAY(SELECT r FROM unnest($1::text[]) r WHERE has_function_privilege(r, p.oid, 'EXECUTE')) AS roles "
            "FROM pg_proc p WHERE p.pronamespace = 'tenancy'::regnamespace AND p.prosecdef "
            "AND p.prorettype <> 'trigger'::regtype",
            list(RUNTIME_ROLES),
        )
        roles = {row["name"]: row["roles"] for row in granted}
        for looked in ("expire_erased", "look_at_erased"):
            assert roles.pop(f"tenancy.{looked}(timestamp with time zone)") == [API]
        assert len(roles) == 8 and all(each == [OFFBOARD] for each in roles.values())
        deletes = await admin.fetchval(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname !~ '^pg_' AND c.relkind IN ('r', 'p') "
            "AND has_table_privilege($1, c.oid, 'DELETE, TRUNCATE')",
            OFFBOARD,
        )
        assert deletes == 0
        await offboard.begin(await closed(admin, ACME, "acme"))
        with pytest.raises(asyncpg.PostgresError, match="read committed"):
            await offboard.fetch("SELECT tenancy.erase_rows(1, now())", isolation="serializable")
        for size in (0, 10001):
            with pytest.raises(asyncpg.PostgresError, match="max_rows"):
                await offboard.fetch("SELECT tenancy.erase_rows($1, now())", size)
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="no tenant is bound"):
            await offboard.connection.fetch("SELECT tenancy.erase_rows(1, now())")

    on(connect, migrated, scenario)


def test_the_catalog_says_what_goes(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, _: Bound) -> None:
        tables = await admin.fetch("SELECT * FROM tenancy.tables_of_tenants()")
        assert {row["table_name"] for row in tables if row["kept"]} == set(KEPT_AFTER_ERASURE)
        assert all(each.why and each.how_long and each.basis for each in KEPT_AFTER_ERASURE.values())
        assert max(row["height"] for row in tables) < 50, "the foreign keys form a circle: nothing could go first"
        of_nobody = {name for name, each in POSTGRESQL.items() if each.by is EnforcedBy.NOBODY}
        # A request for a tenant is no tenant's row: the provisioner deletes it 90 days after it ended (issue #550).
        of_no_tenant = {"tenancy.tenants", "tenancy.tenant_requests"}
        assert {row["table_name"] for row in tables} == set(POSTGRESQL) - of_nobody - of_no_tenant
        # A kept row that references an erased one would stop the erasure half-way.
        links = await admin.fetch(
            "SELECT conrelid::regclass::text AS child, confrelid::regclass::text AS parent FROM pg_constraint "
            "WHERE contype = 'f' AND conrelid::regclass::text = ANY($1)",
            list(KEPT_AFTER_ERASURE),
        )
        assert {row["parent"] for row in links} <= {*KEPT_AFTER_ERASURE, "tenancy.tenants"}

    on(connect, migrated, scenario)


def test_the_erasure_of_one_tenant_is_not_another_s(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        await offboard.begin(await closed(admin, ACME, "acme"))
        await closed(admin, GLOBEX, "globex")
        await admin.execute("INSERT INTO billing.subscriptions (tenant_id, plan) VALUES ($1, 'essencial')", GLOBEX)
        globex = Bound(offboard.connection, GLOBEX)
        for call in ("erase_rows(10, now())", "continue_erasure(true, now())", "end_erasure_look(now())"):
            assert "has not begun" in await refusal(globex.fetch(f"SELECT tenancy.{call}"))
        assert await offboard.erase() == {}
        assert await admin.fetchval("SELECT count(*) FROM billing.subscriptions") == 1

    on(connect, migrated, scenario)


def test_the_count_of_what_a_tenant_holds_is_its_own(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await two_tenants(admin)
        await admin.execute("INSERT INTO billing.subscriptions (tenant_id, plan) VALUES ($1, 'essencial')", GLOBEX)
        counted = await offboard.fetch("SELECT * FROM tenancy.count_tenant_rows()")
        assert not [row for row in counted if row["row_count"]]

    on(connect, migrated, scenario)
