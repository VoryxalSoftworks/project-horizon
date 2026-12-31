"""The numbers of forecasts and plans, attacked with the ClickHouse credentials of support access themselves (issue
#596, ADR-0034): what the store refuses whatever the console's code does. The tables and views come from its
catalog, so one that is added later is attacked as it is."""

# ci: about 60 s

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import asyncpg
import pytest
from console_support import make_tenant
from support_attacks import ADA, BOB, TENANT_ADMIN, Attacker, Connect, approve, as_api, attacker, run, shift

from horizon.core.clickhouse import ClickHouse, ClickHouseError, Credentials, admin_credentials
from horizon.core.clickhouse_support import KEY_SETTING, READER, WRITER, ensure_support_users, support_names
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN, CONSOLE, OWNER, RUNTIME_ROLES, WORKER
from horizon.core.settings import load_settings
from horizon.core.tenant_tables import TENANT_SETTING

pytestmark = pytest.mark.integration

RUN, PLAN = "run_numbers", "plan_numbers"
VIEWS = {  # what each key opens
    RUN: {"support_run_key", "support_run_forecast", "support_run_history", "support_run_files"},
    PLAN: {
        *("support_plan_key", "support_plan_series", "support_plan_series_by_code", "support_plan_edits"),
        *("support_plan_edits_by_code", "support_plan_folds", "support_plan_folds_by_code"),
    },
}
ALL = frozenset().union(*VIEWS.values())
ENDED = "UPDATE tenancy.support_accesses SET ended_by_user = $2 WHERE id = $1"
DENIED, READONLY, AUTHENTICATION, THROWN = 497, 164, 516, 395
THINGS = {"run_numbers": "support_run_forecast", "plan_numbers": "support_plan_series_by_code"}


@dataclass(frozen=True)
class Store:
    """ClickHouse with a row of each tenant in every table behind a view, in one block and so in one granule."""

    clickhouse: ClickHouse
    admin: Credentials
    login: Credentials
    writer: Credentials
    tables: tuple[str, ...]  # those behind the views, and the hashes

    async def seen(self, view: str, key: str | None, who: Credentials | None = None) -> int:
        """How many rows a credential counts in a table or view; -1 when it may not even ask."""
        settings = None if key is None else {KEY_SETTING: key}
        try:
            rows = await self.clickhouse.query(
                who or self.login,
                f"SELECT count() AS n FROM {view}",  # noqa: S608 - from the catalog
                settings=settings,
            )
        except ClickHouseError as error:
            assert error.code == DENIED, error
            return -1
        return int(str(rows[0]["n"]))

    async def opens(self, key: str | None) -> dict[str, int]:
        return {view: await self.seen(view, key) for view in sorted(ALL)}

    async def copy(self, connect: Connect, database: str, tenant: UUID, access: UUID) -> int:
        """What the worker does after an approval: its database role reads the hashes, its ClickHouse user adds them."""
        rows = await as_worker(connect, database, tenant, "SELECT * FROM support.key_hashes($1)", access)
        for row in rows:
            values = {
                "tenant": tenant,
                "access": access,
                "what": row["what"],
                "hash": row["key_hash"],
                "from": f"{row['valid_from'].timestamp():.3f}",
                "until": f"{row['valid_until'].timestamp():.3f}",
            }
            if row["valid_from"] > datetime.now(UTC) + timedelta(seconds=40):
                continue  # the tests are over by then
            await self.clickhouse.execute(
                self.writer,
                "INSERT INTO support_keys SELECT {tenant:UUID}, {access:UUID}, {what:String}, {hash:String}, "
                "toDateTime64({from:String}, 3, 'UTC'), toDateTime64({until:String}, 3, 'UTC')",
                values,
            )
        return len(rows)

    async def plant(self, tenant: UUID, key: str, what: str = RUN, starts: float = -5, ends: float = 600) -> None:
        """A hash that the administrator writes, for a key that the test knows."""
        await self.clickhouse.execute(
            self.admin,
            "INSERT INTO support_keys SELECT {t:UUID}, generateUUIDv4(), {w:String}, {h:String}, "
            "now64(3) + toIntervalMillisecond({s:Int64}), now64(3) + toIntervalMillisecond({e:Int64})",
            {
                "t": tenant,
                "w": what,
                "h": hashlib.sha256(key.encode()).hexdigest(),
                "s": int(starts * 1000),
                "e": int(ends * 1000),
            },
        )


async def as_worker(connect: Connect, database: str, tenant: UUID, sql: str, *args: object) -> list[asyncpg.Record]:
    connection = await connect(WORKER, database)
    try:
        async with connection.transaction():
            await connection.execute(f"SELECT set_config('{TENANT_SETTING}', $1, true)", str(tenant))
            return list(await connection.fetch(sql, *args))
    finally:
        await connection.close()


@asynccontextmanager
async def store(acme: UUID, globex: UUID) -> AsyncIterator[Store]:
    settings = load_settings(local_database_role=ADMIN)
    clickhouse, admin = ClickHouse.from_settings(settings), admin_credentials(settings)
    assert clickhouse is not None and admin is not None
    engine = create_database_engine(settings)
    try:
        await ensure_support_users(clickhouse, admin, engine)
        async with engine.connect() as connection:
            rows = await connection.exec_driver_sql("SELECT purpose, login, password FROM tenancy.support_logins")
            logins = {row.purpose: Credentials(row.login, row.password) for row in rows}
        assert {purpose: each.user for purpose, each in logins.items()} == support_names(clickhouse.database)
        granted = await clickhouse.query(
            admin,
            "SELECT DISTINCT table FROM system.grants WHERE database = {db:String} AND access_type = 'SELECT' "
            "AND user_name IN [{db:String} || '_support_run', {db:String} || '_support_plan'] ORDER BY table",
            {"db": clickhouse.database},
        )
        tables = tuple(str(row["table"]) for row in granted)
        for table in tables:
            if table == "support_keys":
                continue
            # The constraint asks for the tenant of a session, which the administrator has not.
            await clickhouse.execute(admin, f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS own_tenant")
            await clickhouse.execute(
                admin,
                f"INSERT INTO {table} (tenant_id, {_series(table)}) SELECT "  # noqa: S608 - from the catalog
                "arrayJoin([{a:UUID}, {g:UUID}]) AS t, if(t = {a:UUID}, 7, 9)",
                {"a": acme, "g": globex},
            )
        yield Store(clickhouse, admin, logins[READER], logins[WRITER], tables)
    finally:
        await engine.dispose()
        await clickhouse.aclose()


def _series(table: str) -> str:
    return "source" if table == "snapshot_files" else "series_id"


Attack = Callable[[Store, Attacker, UUID], Awaitable[None]]


def attacked(migrated: str, connect: Connect, attack: Attack) -> None:
    async def scenario() -> None:
        acme, globex = await make_tenant("acme"), await make_tenant("globex")
        async with (
            store(acme.tenant_id, globex.tenant_id) as numbers,
            attacker(connect, migrated, acme.tenant_id) as console,
        ):
            await attack(numbers, console, globex.tenant_id)

    run(scenario)


async def number_key(console: Attacker, what: str, record: UUID | str | None, **options: str) -> str | None:
    """The key that PostgreSQL gives to the console's role, for a record of the tenant's log."""
    async with console.connection.transaction(**options):  # type: ignore[arg-type]
        await console.bind(record)
        rows = await console.connection.fetch("SELECT * FROM support.number_key($1)", what)
    return str(rows[0]["key"]) if rows else None


async def opened(connect: Connect, migrated: str, numbers: Store, console: Attacker) -> UUID:
    """An approved access whose hashes the worker has copied."""
    access = await console.ask()
    await approve(connect, migrated, console.tenant, access)
    assert await numbers.copy(connect, migrated, console.tenant, access) >= 2 * 3600 / 5
    return access


def closed(but: set[str] | None = None) -> dict[str, int]:
    return {view: int(view in (but or set())) for view in ALL}


@pytest.fixture
def stack(migrated: str, clickhouse_database: str) -> str:
    return migrated


# ---- with an access: the other tests expect nothing, and this shows that something would come out ----------- #


def test_a_key_opens_one_tenant_and_one_thing(stack: str, connect: Connect) -> None:
    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        access = await opened(connect, stack, numbers, console)
        for what, views in VIEWS.items():
            key = await number_key(console, what, await console.record(what, access))
            assert key is not None
            assert await numbers.opens(key) == closed(views)  # acme's own row, and not globex's
            view = THINGS[what]
            rows = await numbers.clickhouse.query(
                numbers.login,
                f"SELECT toString(series_id) AS s FROM {view}",  # noqa: S608 - from the two above
                settings={KEY_SETTING: key},
            )
            assert rows == [{"s": "7"}]

    attacked(stack, connect, attack)


# ---- without one ------------------------------------------------------------------------------------------ #


def test_no_credential_of_the_console_reads_a_row_without_an_access(stack: str, connect: Connect) -> None:
    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        listed = await numbers.clickhouse.query(
            numbers.admin,
            "SELECT name, engine FROM system.tables WHERE database = {db:String}",
            {"db": numbers.clickhouse.database},
        )
        names = {str(row["name"]) for row in listed}
        views = {str(row["name"]) for row in listed if row["engine"] == "View"}
        assert views == ALL
        await numbers.plant(console.tenant, "kgood")
        good_hash = hashlib.sha256(b"kgood").hexdigest()
        assert await numbers.opens("kgood") == closed(VIEWS[RUN])  # the hash is there: only its key is missing below
        for key in (None, "", "k" + "0" * 64, good_hash, f"k{good_hash}", "kgoo", "kgood ", "%", "' OR 1=1 --"):
            assert await numbers.opens(key) == closed(), key
        for name in names - ALL:
            for key in (None, "kgood"):
                assert await numbers.seen(name, key) == -1, name  # no table, whatever the key
        for name in names:
            for key in (None, "kgood"):
                assert await numbers.seen(name, key, numbers.writer) == -1, name

    attacked(stack, connect, attack)


def test_no_key_is_given_without_an_open_access(stack: str, connect: Connect) -> None:
    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        async def keys(access: UUID, who: str = ADA, **other: object) -> list[str | None]:
            return [await number_key(console, what, await console.record(what, access, who, **other)) for what in VIEWS]

        nothing = [None, None]
        for record in (None, uuid.uuid4()):
            assert [await number_key(console, what, record) for what in VIEWS] == nothing
        assert await keys(uuid.uuid4()) == nothing
        access = await console.ask()
        assert await keys(access) == nothing  # asked for, not answered
        declined = await console.ask()
        sql = "UPDATE tenancy.support_accesses SET answer = 'declined', answered_by = $2 WHERE id = $1"
        await as_api(connect, stack, console.tenant, sql, declined, TENANT_ADMIN)
        assert await keys(declined) == nothing
        for version in (1, 2):
            earlier = await console.ask()
            await approve(connect, stack, console.tenant, earlier, version)
            assert await keys(earlier) == nothing  # the admin was not shown the numbers
            assert not await as_worker(connect, stack, console.tenant, "SELECT * FROM support.key_hashes($1)", earlier)

        await approve(connect, stack, console.tenant, access)
        assert None not in await keys(access)
        assert await keys(access, BOB) == nothing
        assert await keys(access, late=timedelta(seconds=-60)) == nothing
        assert await keys(access, late=timedelta(hours=1)) == nothing
        assert await keys(access, action="support_access.requested") == nothing
        record = await console.record(RUN, access)
        assert await number_key(console, RUN, record) is not None
        assert await number_key(console, PLAN, record) is None  # a record of another thing
        assert await number_key(console, "forecast_runs", await console.record("forecast_runs", access)) is None
        assert await number_key(console, RUN, record, isolation="repeatable_read") is None
        async with attacker(connect, stack, globex) as elsewhere:
            assert await number_key(elsewhere, RUN, record) is None

        # A record that is taken back gives no key: it has to be committed first.
        transaction = console.connection.transaction()
        await transaction.start()
        await console.bind()
        await console.bind(await console.insert_record(RUN, access))
        assert not await console.connection.fetch("SELECT * FROM support.number_key($1)", RUN)
        await transaction.rollback()

        over = await console.ask()
        await approve(connect, stack, console.tenant, over)
        await shift(connect, stack, over, timedelta(hours=1, seconds=1))
        assert await keys(over) == nothing

        admin = await connect(ADMIN, stack)
        try:
            await admin.execute("UPDATE tenancy.tenants SET status = 'closing' WHERE id = $1", console.tenant)
        finally:
            await admin.close()
        assert await keys(access) == nothing

    attacked(stack, connect, attack)


def test_a_key_dies_within_ten_seconds(stack: str, connect: Connect) -> None:
    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        access = await console.ask()
        await approve(connect, stack, console.tenant, access)
        rows = await as_worker(connect, stack, console.tenant, "SELECT * FROM support.key_hashes($1)", access)
        now = datetime.now(UTC)
        ends = max(row["valid_until"] for row in rows)
        assert timedelta(minutes=59) < ends - now < timedelta(minutes=61)
        assert not await as_worker(connect, stack, globex, "SELECT * FROM support.key_hashes($1)", access)
        by_hash = {row["key_hash"]: row for row in rows}
        assert len(by_hash) == len(rows)  # no key is good for two things or two slots
        for what in VIEWS:
            key = await number_key(console, what, await console.record(what, access))
            given_at = await console.connection.fetchval("SELECT clock_timestamp()")  # not this PC's clock
            assert key is not None
            row = by_hash[hashlib.sha256(key.encode()).hexdigest()]
            assert row["what"] == what
            assert row["valid_until"] - row["valid_from"] <= timedelta(seconds=15)
            assert row["valid_until"] - given_at <= timedelta(seconds=10)

        # And ClickHouse keeps to those times.
        await numbers.plant(console.tenant, "kpast", starts=-20, ends=-0.001)
        await numbers.plant(console.tenant, "kfuture", starts=30, ends=60)
        await numbers.plant(console.tenant, "know", ends=1.5)
        assert await numbers.opens("know") == closed(VIEWS[RUN])
        await asyncio.sleep(1.6)
        for dead in ("know", "kpast"):
            assert await numbers.opens(dead) == closed(), dead
        assert await numbers.opens("kfuture") == closed()

    attacked(stack, connect, attack)


def test_the_last_key_ends_with_the_access(stack: str, connect: Connect) -> None:
    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        access = await opened(connect, stack, numbers, console)
        record = await console.record(RUN, access)
        assert await number_key(console, RUN, record) is not None
        await as_api(connect, stack, console.tenant, ENDED, access, TENANT_ADMIN)
        assert await number_key(console, RUN, record) is None  # at once, also with the record of a moment ago
        assert not await as_worker(connect, stack, console.tenant, "SELECT * FROM support.key_hashes($1)", access)

        # The slot in which an access ends by itself: no hash is good for longer than the access.
        brief = await console.ask()
        await approve(connect, stack, console.tenant, brief)
        rows = await as_worker(connect, stack, console.tenant, "SELECT * FROM support.key_hashes($1)", brief)
        ends = await _ends_at(connect, stack, brief)
        assert max(row["valid_until"] for row in rows) == ends

    attacked(stack, connect, attack)


async def _ends_at(connect: Connect, database: str, access: UUID) -> datetime:
    admin = await connect(ADMIN, database)
    try:
        found: datetime = await admin.fetchval("SELECT ends_at FROM tenancy.support_accesses WHERE id = $1", access)
        return found
    finally:
        await admin.close()


# ---- what somebody with a key may learn of others ----------------------------------------------------------- #


async def told(numbers: Store, view: str, key: str) -> bool:
    """Whether a filter of the caller tells that the other tenant's row, whose series is 9, is there. The filter fails
    on it, and a store that runs it before it leaves the row out fails too."""
    column = "source" if view.endswith("files") else "series_id"
    try:
        found = await numbers.clickhouse.query(
            numbers.login,
            f"SELECT count() AS n FROM {view} WHERE throwIf(toString({column}) = '9') = 0",  # noqa: S608
            settings={KEY_SETTING: key},
        )
    except ClickHouseError as error:
        assert error.code == THROWN, error
        return True
    assert found == [{"n": 1}]  # the filter ran, on the tenant's own row
    return False


def test_a_filter_of_the_caller_says_nothing_of_another_tenants_row(stack: str, connect: Connect) -> None:
    """Each table has a row of both tenants in one block. Without the row policy the same question does tell: this is
    why the condition is there and not in the views."""

    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        database = numbers.clickhouse.database
        await numbers.plant(console.tenant, "krun")
        await numbers.plant(console.tenant, "kplan", PLAN)
        rows = await numbers.clickhouse.query(
            numbers.admin,
            "SELECT name, create_table_query AS ddl FROM system.tables WHERE database = {db:String} "
            "AND engine = 'View'",
            {"db": database},
        )
        behind = {str(row["name"]): str(row["ddl"]).rsplit(".", 1)[1].strip() for row in rows}
        assert set(behind.values()) == set(numbers.tables)
        for what, key in ((RUN, "krun"), (PLAN, "kplan")):
            user = f"{database}_support_{what.removesuffix('_numbers')}"
            for view in sorted(VIEWS[what] - {"support_run_key", "support_plan_key"}):
                assert not await told(numbers, view, key), view

                # The condition in the view, as it was first planned, and no policy.
                table = behind[view]
                policy = f"ROW POLICY {user} ON {database}.{table}"
                [kept] = await numbers.clickhouse.query(
                    numbers.admin,
                    "SELECT select_filter AS f FROM system.row_policies WHERE short_name = {u:String} "
                    "AND table = {t:String} AND database = {db:String}",
                    {"u": user, "t": table, "db": database},
                )
                await numbers.clickhouse.execute(numbers.admin, f"DROP {policy}")
                assert await told(numbers, view, key), f"{view}: the attack does not see an open table"
                await numbers.clickhouse.execute(numbers.admin, f"CREATE {policy} USING {kept['f']} TO {user}")
                assert not await told(numbers, view, key), view

    attacked(stack, connect, attack)


def test_a_look_reads_its_part_of_a_table_and_not_the_whole(stack: str, connect: Connect) -> None:
    """The tenant is in a policy and not in the question, and ClickHouse still finds it by the order of the table."""
    rows, run_id = 200_000, uuid.uuid4()

    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        for what in (RUN, PLAN):
            await numbers.plant(console.tenant, what, what)
        for table in ("forecast", "forecast_series_by_code"):
            await numbers.clickhouse.execute(
                numbers.admin,
                f"INSERT INTO {table} (tenant_id, run_id, series_id, item_code) SELECT "  # noqa: S608 - the two above
                "{t:UUID}, {r:UUID}, number, leftPad(toString(number), 6, '0') FROM numbers({n:UInt32})",
                {"t": console.tenant, "r": run_id, "n": rows},
            )
        for what, view, which in (
            (RUN, "support_run_forecast", "series_id = 100000"),
            (PLAN, "support_plan_series_by_code", "item_code >= '100000' AND item_code <= '100049'"),
        ):
            answer = await numbers.clickhouse._send(
                numbers.login,
                f"SELECT count() AS n FROM {view} WHERE run_id = {{r:UUID}} AND {which} FORMAT JSONEachRow",  # noqa: S608
                {"r": run_id},
                {KEY_SETTING: what, "wait_end_of_query": 1},
                body_is_query=True,
            )
            assert json.loads(answer.text)["n"] in (1, "1", 50, "50")
            assert int(json.loads(answer.headers["X-ClickHouse-Summary"])["read_rows"]) < rows / 5, view

    attacked(stack, connect, attack)


def test_the_login_cannot_keep_or_learn_more(stack: str, connect: Connect) -> None:
    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        await numbers.plant(console.tenant, "kgood")
        ask = numbers.clickhouse.query
        for setting in (
            {"use_query_cache": 1},
            {"use_query_condition_cache": 1},
            {"max_execution_time": 60},
            {"max_threads": 8},
            {"readonly": 0},
            {"allow_experimental_analyzer": 0},
            {"optimize_move_to_prewhere": 0},
            {"additional_table_filters": "{'forecast': 'throwIf(series_id = 9) = 0'}"},
            {"SQL_tenant_id": str(globex)},
        ):
            with pytest.raises(ClickHouseError) as refused:
                await ask(numbers.login, "SELECT count() AS n FROM support_run_forecast", settings=setting)
            assert refused.value.code == READONLY, setting
        for sql in (
            "SELECT key_hash FROM support_keys",
            "SELECT * FROM system.query_log",
            "CREATE TEMPORARY TABLE kept AS SELECT * FROM support_run_forecast",
            "CREATE VIEW kept AS SELECT * FROM support_run_forecast",
            "GRANT SELECT ON support_run_forecast TO CURRENT_USER",
            "SELECT * FROM remote('localhost', currentDatabase(), 'forecast')",
            "SELECT * FROM url('http://127.0.0.1:1/', 'CSV', 'x String')",
            "INSERT INTO FUNCTION url('http://127.0.0.1:1/', 'CSV', 'x UInt64') SELECT 1",
        ):
            with pytest.raises(ClickHouseError) as refused:
                await numbers.clickhouse.execute(numbers.login, sql)
            assert refused.value.code in (DENIED, READONLY), sql
        # What it sees of the server names no tenant, and no table but its views.
        names = await ask(numbers.login, "SELECT name FROM system.tables WHERE database = currentDatabase()")
        assert {str(row["name"]) for row in names} <= ALL
        for sql in (
            "SELECT name FROM system.users",
            "SELECT * FROM system.row_policies",
            "SELECT query FROM system.processes",
        ):
            with pytest.raises(ClickHouseError) as refused:
                await ask(numbers.login, sql)
            assert refused.value.code == DENIED
        hashed = hashlib.sha256(b"kgood").hexdigest()
        for key in ("", "kgood"):
            for kind in (
                "EXPLAIN actions = 1, indexes = 1",
                "EXPLAIN QUERY TREE",
                "EXPLAIN PIPELINE",
                "EXPLAIN SYNTAX",
            ):
                for view in ("support_run_forecast", "support_run_history", "support_run_key"):
                    try:
                        shown = str(
                            await ask(
                                numbers.login,
                                f"SELECT * FROM viewExplain('{kind}', '', (SELECT * FROM {view}))",  # noqa: S608
                                settings={KEY_SETTING: key},
                            )
                        )
                    except ClickHouseError as error:
                        shown = str(error)
                    assert str(globex) not in shown
                    assert hashed not in shown or key == "kgood"  # it can hash its own key

    attacked(stack, connect, attack)


def test_the_views_users_cannot_sign_in(stack: str, connect: Connect) -> None:
    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        database = numbers.clickhouse.database
        for user in (f"{database}_support_run", f"{database}_support_plan"):
            for password in ("", "0" * 64):
                with pytest.raises(ClickHouseError) as refused:
                    await numbers.clickhouse.query(Credentials(user, password), "SELECT 1")
                assert refused.value.code == AUTHENTICATION
            # And everything that one of them may read has a policy, or it would read it whole.
            open_tables = await numbers.clickhouse.query(
                numbers.admin,
                "SELECT table FROM system.grants WHERE user_name = {u:String} AND (table, database) NOT IN "
                "(SELECT table, database FROM system.row_policies WHERE has(apply_to_list, {u:String}))",
                {"u": user},
            )
            assert open_tables == []
            roles = await numbers.clickhouse.query(
                numbers.admin, "SELECT 1 FROM system.role_grants WHERE user_name = {u:String}", {"u": user}
            )
            assert roles == []

    attacked(stack, connect, attack)


def test_every_view_has_the_rights_of_one_user_and_reads_no_merge_table(stack: str, connect: Connect) -> None:
    """Over a Merge table the store runs the caller's filter before the policies of the tables below."""

    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        database = numbers.clickhouse.database
        rows = await numbers.clickhouse.query(
            numbers.admin,
            "SELECT name, create_table_query AS ddl FROM system.tables WHERE database = {db:String} "
            "AND engine = 'View'",
            {"db": database},
        )
        for row in rows:
            name, ddl = str(row["name"]), str(row["ddl"])
            of = "run" if name.startswith("support_run_") else "plan"
            assert f"DEFINER = {database}_support_{of} SQL SECURITY DEFINER" in ddl, name
            assert "tenant_id" not in ddl and "quantity" in ddl or "value" not in ddl, name
            assert "_all" not in ddl and "WHERE" not in ddl and "JOIN" not in ddl, name
        [merged] = await numbers.clickhouse.query(
            numbers.admin,
            "SELECT count() AS n FROM system.grants "
            "WHERE startsWith(user_name, {u:String}) AND endsWith(table, '_all')",
            {"u": f"{database}_support"},
        )
        assert merged == {"n": 0}

    attacked(stack, connect, attack)


# ---- PostgreSQL's side ------------------------------------------------------------------------------------- #


def test_no_role_reads_a_seed_or_a_login(stack: str, connect: Connect) -> None:
    async def scenario() -> None:
        for role in RUNTIME_ROLES:
            connection = await connect(role, stack)
            try:
                for table in ("tenancy.support_seeds", "tenancy.support_logins"):
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await connection.fetch(f"SELECT * FROM {table}")  # noqa: S608 - the two above
                for call, may in (
                    ("support.number_key('run_numbers')", role == CONSOLE),
                    ("support.key_hashes(gen_random_uuid())", role == WORKER),
                    ("support.writer_login()", role == WORKER),
                    ("support.key_of('x', 'run_numbers', 1)", False),
                ):
                    if may:
                        await connection.fetch(f"SELECT * FROM {call}")  # noqa: S608 - the calls above
                        continue
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await connection.fetch(f"SELECT * FROM {call}")  # noqa: S608 - the calls above
            finally:
                await connection.close()

    run(scenario)


def test_the_seed_goes_with_the_access(stack: str, connect: Connect) -> None:
    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        async def left() -> tuple[int, int]:
            admin = await connect(ADMIN, stack)
            try:
                return (
                    await admin.fetchval("SELECT count(*) FROM tenancy.support_seeds"),
                    await admin.fetchval("SELECT count(*) FROM core.due_work WHERE kind = 'support-keys'"),
                )
            finally:
                await admin.close()

        assert await left() == (0, 0)
        first, second = await console.ask(), await console.ask()
        assert await left() == (0, 0)
        await approve(connect, stack, console.tenant, first)
        await approve(connect, stack, console.tenant, second)
        assert await left() == (2, 2)
        await as_api(connect, stack, console.tenant, ENDED, first, TENANT_ADMIN)
        assert await left() == (1, 1)
        async with console.connection.transaction():
            await console.bind()
            sql = "UPDATE tenancy.support_accesses SET ended_by_platform = $2 WHERE id = $1"
            await console.connection.execute(sql, second, ADA)
        assert await left() == (0, 0)

    attacked(stack, connect, attack)


def test_new_passwords_let_a_read_on_its_way_finish(stack: str, connect: Connect) -> None:
    async def attack(numbers: Store, console: Attacker, globex: UUID) -> None:
        settings = load_settings(local_database_role=OWNER)  # as the deployed job: the owner, no superuser
        engine = create_database_engine(settings)

        async def stored() -> dict[str, Credentials]:
            admin = await connect(ADMIN, stack)
            try:
                rows = await admin.fetch("SELECT * FROM tenancy.support_logins")
                return {row["purpose"]: Credentials(row["login"], row["password"]) for row in rows}
            finally:
                await admin.close()

        async def signs_in(who: Credentials) -> bool:
            try:
                await numbers.clickhouse.query(who, "SELECT 1")
            except ClickHouseError as error:
                assert error.code == AUTHENTICATION
                return False
            return True

        try:
            before = await stored()
            await ensure_support_users(numbers.clickhouse, numbers.admin, engine)
            assert await stored() == before  # a deploy changes nothing
            await ensure_support_users(numbers.clickhouse, numbers.admin, engine, renew=True)
            after = await stored()
            assert all(after[one].password != before[one].password for one in (READER, WRITER))
            assert all([await signs_in(each) for each in (*before.values(), *after.values())])
            await ensure_support_users(numbers.clickhouse, numbers.admin, engine)
            assert await stored() == after
            assert [await signs_in(each) for each in before.values()] == [False, False]
            assert [await signs_in(each) for each in after.values()] == [True, True]
        finally:
            await engine.dispose()

    attacked(stack, connect, attack)
