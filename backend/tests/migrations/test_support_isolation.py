"""Support access, attacked as the console's own database role (issue #551, ADR-0034): what the database refuses
whatever the console's code does. The views come from the catalog, so one added later is attacked as it is."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta
from uuid import UUID, uuid4

import asyncpg
import pytest
from console_support import make_tenant
from support_attacks import (
    ADA,
    BOB,
    TENANT_ADMIN,
    Attacker,
    Connect,
    approve,
    as_api,
    attacker,
    rows_of,
    run,
    shift,
)

from horizon.core.db_roles import ADMIN, API, CONSOLE, OWNER, RUNTIME_ROLES
from horizon.core.tenant_tables import TENANT_SETTING
from horizon.modules.forecasting.domain.runs import RUN_LIFETIME

pytestmark = pytest.mark.integration

FIRST_VIEWS = {"forecast_runs", "data_loads", "data_quality"}
END = "UPDATE tenancy.support_accesses SET ended_by_user = $2 WHERE id = $1"

Attack = Callable[[Attacker, UUID, list[str]], Awaitable[None]]


def attacked(migrated: str, connect: Connect, attack: Attack) -> None:
    """Runs `attack` on a tenant that has data, beside another one that has data too."""

    async def scenario() -> None:
        acme, globex = await make_tenant("acme"), await make_tenant("globex")
        views = await rows_of(connect, migrated, acme.tenant_id, globex.tenant_id)
        assert set(views) >= FIRST_VIEWS
        async with attacker(connect, migrated, acme.tenant_id) as console:
            await attack(console, globex.tenant_id, views)

    run(scenario)


def test_an_approved_access_opens_every_view(migrated: str, connect: Connect) -> None:
    """The other tests expect nothing to come out: this one shows that something would."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        assert await console.try_all(access, views) == dict.fromkeys(views, 1)  # its own row, and not globex's

    attacked(migrated, connect, attack)


def test_no_view_answers_without_an_approved_access(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        nothing = dict.fromkeys(views, 0)
        assert {view: await console.look(view, None) for view in views} == nothing  # no record at all
        assert {view: await console.look(view, uuid4()) for view in views} == nothing  # one that does not exist
        assert await console.try_all(uuid4(), views) == nothing  # a record of an access that does not exist
        access = await console.ask()
        assert await console.try_all(access, views) == nothing  # asked for, not answered

        declined = await console.ask()
        sql = "UPDATE tenancy.support_accesses SET answer = 'declined', answered_by = $2 WHERE id = $1"
        await as_api(connect, migrated, console.tenant, sql, declined, TENANT_ADMIN)
        assert await console.try_all(declined, views) == nothing

    attacked(migrated, connect, attack)


def test_an_access_that_ended_opens_nothing(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        nothing = dict.fromkeys(views, 0)

        ended = await console.ask()
        await approve(connect, migrated, console.tenant, ended)
        records = {view: await console.record(view, ended) for view in views}
        assert {view: await console.look(view, records[view]) for view in views} == dict.fromkeys(views, 1)
        await as_api(connect, migrated, console.tenant, END, ended, TENANT_ADMIN)
        # At once: also with the records that were good a moment ago.
        assert {view: await console.look(view, records[view]) for view in views} == nothing
        assert await console.try_all(ended, views) == nothing

        over = await console.ask(hours=4)
        await approve(connect, migrated, console.tenant, over)
        await shift(connect, migrated, over, timedelta(hours=3, minutes=59))
        assert await console.try_all(over, views) == dict.fromkeys(views, 1)
        await shift(connect, migrated, over, timedelta(minutes=2))  # nobody has written its end down
        assert await console.try_all(over, views) == nothing

    attacked(migrated, connect, attack)


def test_an_end_is_seen_inside_an_open_transaction(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        record = await console.record("forecast_runs", access)
        query = "SELECT count(*) FROM support.forecast_runs"
        async with console.connection.transaction():
            await console.bind(record)
            assert await console.connection.fetchval(query) == 1
            await as_api(connect, migrated, console.tenant, END, access, TENANT_ADMIN)
            assert await console.connection.fetchval(query) == 0
        # A transaction that would not see the end sees nothing from the start.
        other = await console.ask()
        await approve(connect, migrated, console.tenant, other)
        record = await console.record("forecast_runs", other)
        assert await console.look("forecast_runs", record) == 1
        assert await console.look("forecast_runs", record, isolation="repeatable_read") == 0
        assert await console.look("forecast_runs", record, isolation="serializable") == 0

    attacked(migrated, connect, attack)


def test_another_admins_or_another_tenants_access_opens_nothing(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, globex: UUID, views: list[str]) -> None:
        nothing = dict.fromkeys(views, 0)
        access = await console.ask(ADA)
        await approve(connect, migrated, console.tenant, access)
        assert await console.try_all(access, views, who=BOB) == nothing
        async with attacker(connect, migrated, globex) as elsewhere:
            assert await elsewhere.try_all(access, views) == nothing
            # Acme's record, while bound to globex: the record is acme's, and is not seen.
            record = await console.record("forecast_runs", access)
            assert await console.look("forecast_runs", record) == 1
            assert await elsewhere.look("forecast_runs", record) == 0

    attacked(migrated, connect, attack)


def test_a_tenant_changed_inside_a_statement_opens_nothing(migrated: str, connect: Connect) -> None:
    """The door is asked once a statement, and row-level security reads the bound tenant at each scan. A statement that
    binds another tenant half-way must not carry the answer over to it."""

    async def attack(console: Attacker, globex: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        for view in views:
            statement = (
                "SELECT v.tenant FROM unnest($1::uuid[]) v(tenant) "  # noqa: S608 - the views come from the catalog
                f"CROSS JOIN LATERAL (SELECT set_config('{TENANT_SETTING}', v.tenant::text, true) AS s OFFSET 0) bound "
                f"CROSS JOIN LATERAL (SELECT * FROM support.{view} WHERE bound.s IS NOT NULL OFFSET 0) shown"
            )
            seen = {}
            for name, tenants in (("own first", [console.tenant, globex]), ("other first", [globex, console.tenant])):
                record = await console.record(view, access)
                async with console.connection.transaction():
                    await console.bind(record)
                    for method in ("material", "hashjoin", "mergejoin", "memoize"):  # each tenant gets its own scan
                        await console.connection.execute(f"SET LOCAL enable_{method} = off")
                    rows = await console.connection.fetch(statement, tenants)
                seen[name] = [row["tenant"] for row in rows]
            assert globex not in seen["own first"] + seen["other first"], view
            assert seen["own first"] == [console.tenant], view  # the statement does read, so it would show the hole

    attacked(migrated, connect, attack)


def test_a_read_without_a_committed_record_answers_nothing(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        for view in views:
            query = f"SELECT count(*) FROM support.{view}"  # noqa: S608 - from the catalog
            # Record, read, and take the record back: the trick that would hide a read.
            transaction = console.connection.transaction()
            await transaction.start()
            await console.bind()
            record = await console.insert_record(view, access)
            await console.bind(record)
            assert await console.connection.fetchval(query) == 0
            async with console.connection.transaction():  # a savepoint
                assert await console.connection.fetchval(query) == 0
            await transaction.rollback()
            assert await console.look(view, record) == 0  # and it is not there afterwards

    attacked(migrated, connect, attack)


@pytest.mark.parametrize(
    "wrong",
    [
        {"action": "support_access.requested"},
        {"actor_type": "operator"},
        {"target_type": "tenant"},
        {"late": timedelta(seconds=-60)},
        {"late": timedelta(hours=1)},  # one written ahead, to go on reading after its time
    ],
    ids=str,
)
def test_only_a_fresh_record_of_a_read_counts(migrated: str, connect: Connect, wrong: dict[str, object]) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        for view in views:
            assert await console.look(view, await console.record(view, access)) == 1
            assert await console.look(view, await console.record(view, access, **wrong)) == 0

    attacked(migrated, connect, attack)


def test_a_record_opens_only_the_view_it_names(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        for named in views:
            record = await console.record(named, access)
            opened = {view: await console.look(view, record) for view in views}
            assert opened == {view: int(view == named) for view in views}

    attacked(migrated, connect, attack)


def test_a_closed_tenant_shows_nothing(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        admin = await connect(ADMIN, migrated)
        try:
            await admin.execute("UPDATE tenancy.tenants SET status = 'closing' WHERE id = $1", console.tenant)
        finally:
            await admin.close()
        assert await console.try_all(access, views) == dict.fromkeys(views, 0)

    attacked(migrated, connect, attack)


def test_the_console_role_cannot_answer_a_request(migrated: str, connect: Connect) -> None:
    """Nor give itself hours, another reader, or an access that is already approved."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        new = "INSERT INTO tenancy.support_accesses (tenant_id, id, requested_by, reason, hours, {column}) VALUES "
        new += "($1, gen_random_uuid(), 'ada', 'The forecast of December failed', 1, {value})"
        attempts: list[tuple[str, tuple[object, ...]]] = [
            ("UPDATE tenancy.support_accesses SET answer = 'approved'", ()),
            ("UPDATE tenancy.support_accesses SET answered_by = 'somebody'", ()),
            ("UPDATE tenancy.support_accesses SET answered_at = now()", ()),
            ("UPDATE tenancy.support_accesses SET ends_at = now() + interval '1 year'", ()),
            ("UPDATE tenancy.support_accesses SET hours = 4", ()),
            ("UPDATE tenancy.support_accesses SET requested_by = 'bob'", ()),
            ("UPDATE tenancy.support_accesses SET ended_at = NULL", ()),
            ("UPDATE tenancy.support_accesses SET ended_by_user = 'somebody'", ()),
            ("UPDATE tenancy.support_accesses SET lapsed = false", ()),
            ("DELETE FROM tenancy.support_accesses", ()),
            ("SELECT answered_by FROM tenancy.support_accesses", ()),
            (new.format(column="answer", value="'approved'"), (console.tenant,)),
            (new.format(column="ends_at", value="now()"), (console.tenant,)),
            (new.format(column="answer_by", value="now()"), (console.tenant,)),
            ("SELECT count(*) FROM forecasting.runs", ()),
            ("SELECT count(*) FROM audit.events", ()),
            (
                "INSERT INTO core.outbox (tenant_id, event_id, topic, payload) VALUES ($1, $1, 'a.b', '{}')",
                (console.tenant,),
            ),
            ("SELECT count(*) FROM core.due_work", ()),
            ("CREATE OR REPLACE FUNCTION support.reading(what text) RETURNS boolean LANGUAGE sql AS 'SELECT true'", ()),
            ("SET LOCAL ROLE horizon_owner", ()),
            ("SET LOCAL ROLE api_rt", ()),
            ("SET LOCAL session_replication_role = replica", ()),
        ]
        for sql, args in attempts:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with console.connection.transaction():
                    await console.bind()
                    await console.connection.execute(sql, *args)
        assert await console.try_all(access, views) == dict.fromkeys(views, 0)

    attacked(migrated, connect, attack)


def test_no_role_sets_a_time(migrated: str, connect: Connect) -> None:
    """The database's owner, too, gets the times of the trigger, and each step once."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute(f"SET {TENANT_SETTING} = '{console.tenant}'")
            access = uuid4()
            row = await owner.fetchrow(
                "INSERT INTO tenancy.support_accesses (tenant_id, id, requested_by, reason, hours, requested_at, "
                "answer_by, answer, answered_by, answered_at, ends_at) VALUES ($1, $2, 'ada', 'A synthetic reason', 2, "
                "'2020-01-01', '2099-01-01', 'approved', 'x', '2020-01-01', '2020-01-01') RETURNING *",
                console.tenant,
                access,
            )
            assert row["answer"] is None and row["ends_at"] is None
            assert row["answer_by"] - row["requested_at"] == timedelta(hours=72)
            answer = (
                "UPDATE tenancy.support_accesses SET answer = 'approved', answered_by = 'x', "
                "ends_at = '2099-01-01' WHERE id = $1 RETURNING ends_at - answered_at"
            )
            assert await owner.fetchval(answer, access) == timedelta(hours=2)
            for change in (
                "answer = 'declined'",  # answered once
                "hours = 4",
                "reason = 'Another synthetic reason'",
                "reads = 5",
                "lapsed = true",  # its time is not over
                "reads = 1, ended_by_user = 'x'",  # two steps at once
                "ends_at = '2099-01-01'",  # no step at all
            ):
                with pytest.raises(asyncpg.CheckViolationError):
                    await owner.execute(f"UPDATE tenancy.support_accesses SET {change}")  # noqa: S608 - the above
            await owner.execute("UPDATE tenancy.support_accesses SET ended_by_user = 'x'")
            for change in ("ended_by_user = NULL", "ended_by_platform = 'x'", "reads = 1", "lapsed = true"):
                with pytest.raises(asyncpg.CheckViolationError, match="has ended"):
                    await owner.execute(f"UPDATE tenancy.support_accesses SET {change}")  # noqa: S608 - the above
        finally:
            await owner.close()

    attacked(migrated, connect, attack)


@pytest.mark.parametrize("hours", [0, 5])
def test_an_access_never_lasts_more_than_four_hours(migrated: str, connect: Connect, hours: int) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        with pytest.raises(asyncpg.CheckViolationError):
            await console.ask(hours=hours)

    attacked(migrated, connect, attack)


def test_an_answer_that_comes_late_is_refused(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await shift(connect, migrated, access, timedelta(hours=72, minutes=1))
        with pytest.raises(asyncpg.CheckViolationError, match="does not wait"):
            await approve(connect, migrated, console.tenant, access)

    attacked(migrated, connect, attack)


def test_the_views_show_only_the_listed_columns(migrated: str, connect: Connect) -> None:
    """Reviewed by hand: no id of a user, no key or place of a file, no hash, no secret."""

    async def scenario() -> dict[str, list[str]]:
        connection = await connect(CONSOLE, migrated)
        try:
            rows = await connection.fetch(
                "SELECT c.relname, a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid "
                "WHERE c.relnamespace = 'support'::regnamespace AND a.attnum > 0 ORDER BY c.relname, a.attnum"
            )
            shown: dict[str, list[str]] = {}
            for row in rows:
                shown.setdefault(row["relname"], []).append(row["attname"])
            return shown
        finally:
            await connection.close()

    assert asyncio.run(scenario()) == {
        "data_loads": [
            *("id", "filename", "file_format", "size", "status", "rejection", "created_at"),
            *("batch_id", "dataset", "batch_status", "rows", "problems", "window_first", "window_last"),
            *("batch_created_at", "batch_finished_at"),
        ],
        "data_quality": ["batch_id", "grain", "rows", "findings", "totals", "created_at"],
        "forecast_runs": [
            *("id", "scope", "status", "error_code", "as_of", "horizon", "snapshot_id", "inventory_snapshot_id"),
            *("configuration", "code_version", "created_at", "finished_at", "published_at"),
        ],
    }


def test_every_view_asks_and_only_the_console_reads_them(migrated: str, connect: Connect) -> None:
    async def scenario() -> tuple[list[asyncpg.Record], set[str]]:
        owner = await connect(OWNER, migrated)
        try:
            views = await owner.fetch(
                "SELECT c.relname AS name, c.relkind AS kind, r.rolname AS owner, "
                "coalesce(c.reloptions, '{}') AS options, pg_get_viewdef(c.oid) AS query "
                "FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
                "WHERE c.relnamespace = 'support'::regnamespace"
            )
            readers = await owner.fetch(
                "SELECT r.rolname FROM pg_roles r CROSS JOIN pg_class c WHERE r.rolname = ANY($1::text[]) "
                "AND c.relnamespace = 'support'::regnamespace AND has_table_privilege(r.oid, c.oid, 'SELECT')",
                list(RUNTIME_ROLES),
            )
            return views, {row["rolname"] for row in readers}
        finally:
            await owner.close()

    views, readers = asyncio.run(scenario())

    assert readers == {CONSOLE}
    for view in views:
        assert (view["kind"], view["owner"]) == (b"v", OWNER), view["name"]
        assert "security_barrier=true" in view["options"], view["name"]
        assert "security_invoker=true" not in view["options"], view["name"]
        # Its rows are those of the tenant that the door names, not only of the one bound when they are read.
        asked = rf"\btenant_id = \( SELECT support\.reading\('{view['name']}'::text\) AS reading\)"
        assert re.search(asked, view["query"]), view["query"]


def test_a_run_that_was_lost_is_shown_as_failed(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        seen = []
        for age in (RUN_LIFETIME - timedelta(minutes=5), RUN_LIFETIME + timedelta(minutes=5)):
            admin = await connect(ADMIN, migrated)
            try:
                sql = "UPDATE forecasting.runs SET created_at = now() - $2::interval WHERE tenant_id = $1"
                await admin.execute(sql, console.tenant, age)
            finally:
                await admin.close()
            record = await console.record("forecast_runs", access)
            async with console.connection.transaction():
                await console.bind(record)
                seen.append(
                    tuple(await console.connection.fetchrow("SELECT status, error_code FROM support.forecast_runs"))
                )
        assert seen == [("running", None), ("failed", "run_lost")]

    attacked(migrated, connect, attack)


def test_no_statement_of_the_api_role_makes_a_request(migrated: str, connect: Connect) -> None:
    """The two sides are never one: whoever answers cannot ask."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        for sql in (
            "INSERT INTO tenancy.support_accesses (tenant_id, id, requested_by, reason, hours) "
            "VALUES ($1, gen_random_uuid(), 'ada', 'The forecast of December failed', 1)",
            "SELECT count(*) FROM support.forecast_runs WHERE $1::uuid IS NOT NULL",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await as_api(connect, migrated, console.tenant, sql, console.tenant)

    assert API != CONSOLE
    attacked(migrated, connect, attack)


@pytest.mark.parametrize(
    ("view", "order", "index"),
    [("forecast_runs", "created_at DESC, id DESC", "runs_by_creation"), ("data_loads", "id DESC", "uploads_pkey")],
)
def test_a_page_reads_its_own_rows_only(migrated: str, connect: Connect, view: str, order: str, index: str) -> None:
    """A barrier view is planned by itself: it has to say its order, or each page sorts every row of the tenant."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        async with console.connection.transaction():
            await console.bind()
            await console.connection.execute("SET LOCAL enable_seqscan = off")  # the tables are nearly empty here
            sql = f"EXPLAIN SELECT * FROM support.{view} ORDER BY {order} LIMIT 51"  # noqa: S608 - the cases above
            plan = "\n".join(row[0] for row in await console.connection.fetch(sql))
        assert index in plan
        assert "Sort" not in plan and "Hash" not in plan, plan

    attacked(migrated, connect, attack)
