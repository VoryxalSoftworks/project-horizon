"""The cross-tenant suite, storage half (issue #19, 08-multi-tenancy-and-security §4.4): every tenant table of
PostgreSQL as every role, and every ClickHouse table as every tenant user, attacked with another tenant's id.

The targets come from the databases' own catalogs, so a new table is attacked without a change here. Each sweep
returns what leaked; the tests after it break a policy in their own throwaway database and expect the same sweep to
name the leak. `test_cross_tenant_access.py` is the other half: the API, activities, cache, lake and exports.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

import asyncpg
import pytest
from test_clickhouse_projections import ACCESS_DENIED, Serving, run_with_serving

from horizon.core.clickhouse import ClickHouseError, Credentials, identifier
from horizon.core.db_roles import ADMIN, API, CONSOLE, OWNER, RUNTIME_ROLES, WORKER
from horizon.core.tenant_tables import CROSS_TENANT_INDEX, TENANT_SETTING, tenant_isolation_statements

pytestmark = pytest.mark.integration

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]  # the `connect` fixture
ACME, GLOBEX = uuid.uuid4(), uuid.uuid4()  # the tenant attacked, and the one that attacks

# ---- PostgreSQL ------------------------------------------------------------------------------------------- #

# Relations that hold tenants' rows: a `tenant_id` column, or the isolation policy on another one (the tenants
# table, by its `id`). Partitions are reached through their table, and no role is granted one directly.
RELATIONS = """
SELECT c.oid, n.nspname || '.' || c.relname AS name, c.relkind IN ('r', 'p') AS is_table,
       CASE WHEN EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id'
                         AND NOT a.attisdropped) THEN 'tenant_id' ELSE 'id' END AS tenant_column
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND NOT c.relispartition
  AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
  AND (EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped)
       OR EXISTS (SELECT FROM pg_policy p WHERE p.polrelid = c.oid AND p.polname = 'tenant_isolation'))
ORDER BY 1
"""
COLUMNS = """
SELECT a.attname AS name, format_type(a.atttypid, NULL) AS type,
       a.attnotnull AND NOT a.atthasdef AND a.attidentity = '' AND a.attgenerated = '' AS required
FROM pg_attribute a WHERE a.attrelid = $1::oid AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum
"""
# A value for a required column. Unique where a key may hold the column.
VALUES = {
    "uuid": "gen_random_uuid()",
    "text": "gen_random_uuid()::text",
    "character varying": "gen_random_uuid()::text",
    "bytea": "uuid_send(gen_random_uuid())",
    "jsonb": "'{}'::jsonb",
    "smallint": "1",
    "integer": "1",
    "bigint": "1",
    "numeric": "1",
    "double precision": "1",
    "boolean": "false",
    "date": "current_date",
    "timestamp with time zone": "now()",
    "time without time zone": "localtime",
}

# The one read across tenants by design: the admin console's directory of tenants, these columns only (ADR-0031).
DIRECTORY = f"{CONSOLE} read tenancy.tenants"
DIRECTORY_COLUMNS = {"id", "slug", "name", "status", "created_at"}

# Columns some rule of its own reads, beyond the tenant: only a delivered event may be deleted.
# The worker deletes the lines of a copy that it still prepares.
COPY = "'5a3e1c7d-0000-4000-8000-000000000145'::uuid"
FILLED = {
    "core.outbox": {"dispatched_at": "now()"},
    "suppliers.copies": {"id": COPY},
    "suppliers.copy_lines": {"copy_id": COPY},
}


@dataclass(frozen=True)
class Relation:
    oid: int  # looking a name up needs USAGE on its schema, which not every role has
    name: str
    tenant_column: str
    is_table: bool
    columns: dict[str, str]  # name → type
    required: frozenset[str]

    def insert(self, columns: Sequence[str], **given: str) -> str:
        """One row of the tenant `$1`, with the SQL of the columns in `given`."""
        given = {**given, self.tenant_column: "$1::uuid"}
        values = [given[name] if name in given else self._value(name) for name in columns]
        names = ", ".join(f'"{name}"' for name in columns)
        return f"INSERT INTO {self.name} ({names}) VALUES ({', '.join(values)})"  # noqa: S608 - names from the catalog

    def _value(self, column: str) -> str:
        kind = self.columns[column]
        if kind.endswith("[]"):
            return f"'{{}}'::{kind}"
        assert kind in VALUES, f"{self.name}.{column}: add a value of the type {kind} to VALUES"
        return VALUES[kind]


async def relations(connection: asyncpg.Connection) -> list[Relation]:
    found = []
    for row in await connection.fetch(RELATIONS):
        columns = await connection.fetch(COLUMNS, row["oid"])
        found.append(
            Relation(
                row["oid"],
                row["name"],
                row["tenant_column"],
                row["is_table"],
                {column["name"]: column["type"] for column in columns},
                frozenset(column["name"] for column in columns if column["required"]) | {row["tenant_column"]},
            )
        )
    return found


async def populate(admin: asyncpg.Connection) -> list[Relation]:
    """One row of each tenant in every tenant table. The rows only have to exist, so the tables' checks are dropped
    and their foreign keys and triggers do not run: this is a throwaway database, and no rule about a value is under
    test. Row-level security is untouched; the administrator is a superuser, which it does not bind."""
    found = await relations(admin)
    await admin.execute("SET session_replication_role = replica")
    for relation in found:
        if not relation.is_table:
            continue
        for check in await admin.fetch(
            "SELECT conname FROM pg_constraint WHERE conrelid = $1::oid AND contype = 'c' AND conislocal",
            relation.oid,
        ):
            await admin.execute(f'ALTER TABLE {relation.name} DROP CONSTRAINT "{check["conname"]}"')
        filled = FILLED.get(relation.name, {})
        for tenant in (ACME, GLOBEX):
            await admin.execute(relation.insert(sorted(relation.required | set(filled)), **filled), tenant)
    await admin.execute("SET session_replication_role = origin")
    return found


async def attempt(
    connection: asyncpg.Connection, bound: uuid.UUID | None, sql: str, *args: object
) -> int | asyncpg.PostgresError:
    """How many rows `sql` reached with the tenant `bound`, or the error it met. Always rolled back."""
    transaction = connection.transaction()
    await transaction.start()
    try:
        await connection.execute(f"SELECT set_config('{TENANT_SETTING}', $1, true)", str(bound) if bound else "")
        if sql.startswith("SELECT"):
            return int(await connection.fetchval(sql, *args))
        return int((await connection.execute(sql, *args)).rsplit(" ", 1)[1])
    except asyncpg.PostgresError as error:
        return error
    finally:
        await transaction.rollback()


def _refused(outcome: int | asyncpg.PostgresError) -> bool:
    """Whether the policy hid or refused the row. Any other error is the database looking at it."""
    return outcome == 0 or (
        isinstance(outcome, asyncpg.InsufficientPrivilegeError) and "row-level security" in str(outcome)
    )


async def statements(connection: asyncpg.Connection, relation: Relation) -> dict[str, str]:
    """What the connection's role may do to `relation`, as statements that reach the tenant `$1`'s rows."""

    async def columns(privilege: str) -> list[str]:
        rows = await connection.fetch(
            "SELECT a.attname AS name FROM pg_attribute a WHERE a.attrelid = $1::oid AND a.attnum > 0 "
            "AND NOT a.attisdropped AND a.attgenerated = '' AND has_column_privilege(a.attrelid, a.attnum, $2) "
            "ORDER BY a.attnum",
            relation.oid,
            privilege,
        )
        return [row["name"] for row in rows]

    if not await connection.fetchval(
        "SELECT has_schema_privilege(relnamespace, 'USAGE') FROM pg_class WHERE oid = $1::oid", relation.oid
    ):
        return {}
    where = f'WHERE "{relation.tenant_column}" = $1::uuid'
    found: dict[str, str] = {}
    readable, writable, insertable = await columns("SELECT"), await columns("UPDATE"), await columns("INSERT")
    if relation.tenant_column in readable:
        found["read"] = f"SELECT count(*) FROM {relation.name} {where}"  # noqa: S608 - names from the catalog
        both = [name for name in writable if name in readable]
        if both:
            found["update"] = f'UPDATE {relation.name} SET "{both[0]}" = "{both[0]}" {where}'  # noqa: S608
        if await connection.fetchval("SELECT has_table_privilege($1::oid, 'DELETE')", relation.oid):
            found["delete"] = f"DELETE FROM {relation.name} {where}"  # noqa: S608
    if relation.is_table and relation.tenant_column in insertable:
        given = {name: sql for name, sql in FILLED.get(relation.name, {}).items() if name in relation.required}
        found["insert"] = relation.insert([name for name in insertable if name in relation.required], **given)
    return found


@dataclass(frozen=True)
class Swept:
    leaks: list[str]  # "<role> <verb> <relation>" that reached the other tenant's rows
    vacuous: list[str]  # the same attack finds nothing for the tenant itself either: it proves nothing
    attacked: set[str]  # the relations at least one role was tried on


async def sweep(connect: Connect, database: str, found: Sequence[Relation]) -> Swept:
    """Every statement each role may run, on acme's rows: as globex, and with no tenant bound."""
    swept = Swept([], [], set())
    for role in (*RUNTIME_ROLES, OWNER):
        connection = await connect(role, database)
        try:
            for relation in found:
                if relation.name == CROSS_TENANT_INDEX:
                    continue  # read across tenants by design (ADR-0020); test_tenant_isolation.py guards its columns
                for verb, sql in (await statements(connection, relation)).items():
                    what = f"{role} {verb} {relation.name}"
                    swept.attacked.add(relation.name)
                    if not all([_refused(await attempt(connection, bound, sql, ACME)) for bound in (GLOBEX, None)]):
                        swept.leaks.append(what)
                    if _refused(await attempt(connection, ACME, sql, ACME)):
                        swept.vacuous.append(what)
        finally:
            await connection.close()
    return swept


def with_rows(
    connect: Connect, database: str, scenario: Callable[[asyncpg.Connection, list[Relation]], Awaitable[None]]
) -> None:
    async def main() -> None:
        admin = await connect(ADMIN, database)
        try:
            await scenario(admin, await populate(admin))
        finally:
            await admin.close()

    asyncio.run(main())


@pytest.mark.whole
def test_no_role_reaches_another_tenants_row_in_any_table(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, found: list[Relation]) -> None:
        swept = await sweep(connect, migrated, found)

        # Equal, not a subset: another leak fails, and so does the exception once the directory no longer needs it.
        assert swept.leaks == [DIRECTORY]
        readable = await admin.fetch(
            "SELECT attname FROM pg_attribute WHERE attrelid = 'tenancy.tenants'::regclass AND attnum > 0 "
            "AND NOT attisdropped AND has_column_privilege($1, attrelid, attnum, 'SELECT')",
            CONSOLE,
        )
        assert {row["attname"] for row in readable} == DIRECTORY_COLUMNS
        assert swept.vacuous == [], "the row populate() makes is one this statement skips: add the column to FILLED"
        assert {relation.name for relation in found} - swept.attacked == {CROSS_TENANT_INDEX}

    with_rows(connect, migrated, scenario)


def test_a_broken_policy_makes_the_table_sweep_fail(migrated: str, connect: Connect) -> None:
    """Each break is one a migration could make; only the statements it opens are reported."""

    async def scenario(admin: asyncpg.Connection, found: list[Relation]) -> None:
        by_name = {relation.name: relation for relation in found}

        async def leaks(name: str, *breaks: str) -> list[str]:
            for statement in breaks:
                await admin.execute(statement)
            return (await sweep(connect, migrated, [by_name[name]])).leaks

        disabled = await leaks("forecasting.runs", "ALTER TABLE forecasting.runs DISABLE ROW LEVEL SECURITY")
        readable = await leaks("catalog.items", "CREATE POLICY also ON catalog.items FOR SELECT USING (true)")
        writable = await leaks(
            "forecasting.published_runs",
            "CREATE POLICY also ON forecasting.published_runs FOR INSERT WITH CHECK (true)",
        )
        not_forced = await leaks("billing.usage_daily", "ALTER TABLE billing.usage_daily NO FORCE ROW LEVEL SECURITY")

        assert {f"{role} read forecasting.runs" for role in (API, WORKER)} <= set(disabled)
        assert f"{WORKER} update forecasting.runs" in disabled and f"{WORKER} insert forecasting.runs" in disabled
        assert {f"{role} read catalog.items" for role in (API, WORKER)} <= set(readable)
        assert not [leak for leak in readable if " insert " in leak]
        assert set(writable) == {f"{role} insert forecasting.published_runs" for role in (WORKER, OWNER)}
        assert not_forced and all(leak.startswith(OWNER) for leak in not_forced)

    with_rows(connect, migrated, scenario)


def test_a_new_table_is_swept_without_a_change_here(migrated: str, connect: Connect) -> None:
    async def main() -> Swept:
        owner, admin = await connect(OWNER, migrated), await connect(ADMIN, migrated)
        try:
            for name in ("careless", "sound"):
                await owner.execute(f"CREATE TABLE public.{name} (tenant_id uuid NOT NULL, note text NOT NULL)")
                await owner.execute(f'GRANT SELECT ON public.{name} TO "{API}"')
            for statement in tenant_isolation_statements("sound"):
                await owner.execute(statement)
            found = [relation for relation in await populate(admin) if relation.name.startswith("public.")]
            return await sweep(connect, migrated, found)
        finally:
            await owner.close()
            await admin.close()

    swept = asyncio.run(main())

    assert f"{API} read public.careless" in swept.leaks
    assert swept.attacked == {"public.careless", "public.sound"}
    assert not [leak for leak in swept.leaks if "sound" in leak]


# Functions that run with their owner's rights: how each is called, and how many rows it takes from the tenant bound.
# They keep the newest 26 snapshots of a grain, so 27 leave one to remove.
GRAIN = '{"keys": ["item_code"], "bucket": "week"}'
AGENT = "0197f2f4-0000-7000-8000-000000000329"
PLAN = uuid.UUID(int=32)  # a published plan version of acme whose time to freeze has come
DEFINERS = {
    "ingestion.revoke_agent": f"SELECT coalesce(ingestion.revoke_agent('{AGENT}')::int, 0)",
    "billing.expire_usage": "SELECT days FROM billing.expire_usage(now())",
    "forecasting.expire_runs": "SELECT expired FROM forecasting.expire_runs(10, now())",
    "planning.expire_frozen_plans": "SELECT expired FROM planning.expire_frozen_plans(10, now())",
    "planning.freeze_due_plan": f"SELECT planning.freeze_due_plan('{PLAN}', 'a workflow')::int",
    "core.redrive_outbox": "SELECT coalesce(sum(redriven), 0) FROM core.redrive_outbox(NULL)",
    "audit.clear_addresses": "SELECT cleared FROM audit.clear_addresses(10, now())",
    "ingestion.remove_demand_snapshots": (
        f"SELECT count(*) FROM ingestion.remove_demand_snapshots('{GRAIN}'::jsonb, 26, 10)"  # noqa: S608 - a constant
    ),
    "ingestion.remove_inventory_snapshots": (
        f"SELECT count(*) FROM ingestion.remove_inventory_snapshots('{GRAIN}'::jsonb, 26, 10)"  # noqa: S608 - a constant
    ),
}
# A month of the audit log belongs to every tenant and goes for all at once (08 §10): no tenant, month or date can be
# named, and any tenant's hold stops it (test_audit_retention.py).
FOR_EVERY_TENANT = {"audit.drop_expired_month"}
# Whether the console may read a tenant's data, in a transaction that names a record of it: test_support_isolation.py.
SUPPORT = {"support.reading"}
# The keys to the numbers in ClickHouse: test_support_numbers_isolation.py attacks each.
SUPPORT |= {"support.number_key", "support.key_hashes", "support.writer_login"}
# They answer to a person whom the tenant let in, and `customers` and `has_customers` read the one directory by person:
# test_supplier_isolation.py attacks each.
SUPPLIERS = {
    "supplier_portal.accept",
    "supplier_portal.copies",
    "supplier_portal.copy_lines",
    "supplier_portal.customers",
    "supplier_portal.mark_opened",
    "suppliers.has_customers",
}
# They act only on a tenant whose erasure has begun, and not for another one: test_tenant_erasure.py.
ERASURE = {
    "tenancy.begin_erasure",
    "tenancy.certificate_facts",
    "tenancy.certify_erasure",
    "tenancy.continue_erasure",
    "tenancy.count_tenant_rows",
    "tenancy.end_erasure_look",
    "tenancy.erase_rows",
    "tenancy.expire_erased",
    "tenancy.known_users",
    "tenancy.look_at_erased",
}


def test_functions_with_their_owners_rights_act_on_the_bound_tenant_only(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, found: list[Relation]) -> None:
        listed = await admin.fetch(
            "SELECT n.nspname || '.' || p.proname AS name, r.rolname AS role FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace CROSS JOIN pg_roles r "
            "WHERE p.prosecdef AND p.prorettype <> 'trigger'::regtype AND r.rolname = ANY($1::text[]) "
            "AND has_function_privilege(r.oid, p.oid, 'EXECUTE') ORDER BY 1",
            list(RUNTIME_ROLES),
        )
        assert {row["name"] for row in listed} == set(DEFINERS) | FOR_EVERY_TENANT | SUPPORT | SUPPLIERS | ERASURE, (
            "add how to call the new SECURITY DEFINER function to DEFINERS, with one row it takes from acme"
        )
        await admin.execute("SET session_replication_role = replica")
        await admin.execute("UPDATE core.outbox SET parked_at = now() WHERE tenant_id = $1", ACME)
        for table in ("ingestion.demand_snapshots", "ingestion.inventory_snapshots"):
            relation = next(one for one in found if one.name == table)
            await admin.execute(f"DELETE FROM {table}")  # noqa: S608 - the two names above
            for version in range(1, 28):
                row = relation.insert(sorted(relation.required), grain=f"'{GRAIN}'::jsonb", version=str(version))
                await admin.execute(row, ACME)
        # A run and a frozen plan of acme past their retention, which nothing holds.
        for table in (
            "tenancy.retention_holds",
            "forecasting.published_runs",
            "forecasting.run_pins",
            "forecasting.exports",
            "forecasting.expired_runs",
            "planning.expired_plans",
        ):
            await admin.execute(f"DELETE FROM {table}")  # noqa: S608 - the names above
        for change in (
            "forecasting.runs SET status = 'completed', finished_at = now() - interval '500 days'",
            "planning.plan_versions SET status = 'frozen', frozen_at = now() - interval '3 years', based_on = NULL",
            "billing.usage_daily SET day = current_date - 3000",
            "audit.events SET occurred_at = now() - interval '7 months', ip = '192.0.2.1', "
            "address_salt = sha256('salt'), address_proof = sha256('proof')",
            f"ingestion.agents SET id = '{AGENT}', status = 'active'",
            "billing.subscriptions SET plan = 'essencial', updated_at = now() - interval '60 days'",
        ):
            await admin.execute(f"UPDATE {change} WHERE tenant_id = $1", ACME)  # noqa: S608 - the changes above
        await admin.execute(
            "INSERT INTO planning.plan_versions (tenant_id, id, scope, version, name, run_id, created_by, status, "
            "submitted_at, submitted_by, published_at, published_by, freezes_at) SELECT $1, $2, 'due', 1, 'Due', "
            "gen_random_uuid(), 'u', 'published', now(), 'u', now(), 'u', now()",
            ACME,
            PLAN,
        )
        await admin.execute("SET session_replication_role = origin")

        for name, role in ((row["name"], row["role"]) for row in listed if row["name"] in DEFINERS):
            connection = await connect(role, migrated)
            try:
                as_globex = await attempt(connection, GLOBEX, DEFINERS[name])
                as_acme = await attempt(connection, ACME, DEFINERS[name])
            finally:
                await connection.close()
            assert (as_globex, as_acme) == (0, 1), name

    with_rows(connect, migrated, scenario)


# ---- ClickHouse ------------------------------------------------------------------------------------------- #


NO_TENANT = {"schema_migrations"}  # which migrations ran
# For the support of Horizon, which test_support_numbers_isolation.py attacks: nothing of them is for a tenant's users.
OF_SUPPORT = "support_"


async def serving_tables(s: Serving, database: str) -> list[str]:
    """Every table and view but `NO_TENANT` and `OF_SUPPORT`; each must hold its rows' tenant in `tenant_id`."""
    rows = await s.clickhouse.query(
        s.admin,
        "SELECT t.name AS table, (t.database, t.name) IN "
        "(SELECT database, table FROM system.columns WHERE name = 'tenant_id') AS keyed "
        "FROM system.tables t WHERE t.database = {db:String} ORDER BY table",
        {"db": database},
    )
    tables = {str(row["table"]): bool(row["keyed"]) for row in rows}
    found = {name: keyed for name, keyed in tables.items() if name not in NO_TENANT and not name.startswith(OF_SUPPORT)}
    assert all(found.values()), f"give the table a tenant_id, or list it in NO_TENANT with what it holds: {found}"
    return list(found)


async def sweep_serving(s: Serving, tables: Sequence[str], acme: uuid.UUID, globex: uuid.UUID) -> list[str]:
    """What globex's two users reach of acme's rows. Every table holds one row of acme at least."""
    leaks = []
    for table in tables:
        name = identifier(table)
        seen = f"SELECT count() AS n FROM {name} WHERE tenant_id = {{acme:UUID}}"  # noqa: S608 - from the catalog
        assert await s.count(acme, seen, {"acme": acme}) > 0, f"{table} has no row to find"
        for user in (await s.identities.reader(globex), await s.identities.batch(globex)):
            try:
                [row] = await s.clickhouse.query(user, seen, {"acme": acme})
            except ClickHouseError as error:
                assert error.code == ACCESS_DENIED, error
            else:
                if int(str(row["n"])):
                    leaks.append(f"read {table}")
            if await writes(s, table, user, acme):
                leaks.append(f"insert {table}")
    return leaks


async def writes(s: Serving, table: str, by: Credentials, of: uuid.UUID) -> bool:
    """Whether the user `by` can insert a row of `of`. Every other column takes its type's default."""
    try:
        await s.clickhouse.execute(
            by,
            f"INSERT INTO {identifier(table)} (tenant_id) VALUES ({{of:UUID}})",  # noqa: S608 - from the catalog
            {"of": of},
        )
    except ClickHouseError:
        return False
    return True


def test_no_tenant_user_reaches_another_tenants_projection(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme, globex = await s.tenant(), await s.tenant()
        tables = await serving_tables(s, clickhouse_database)
        assert tables
        merged = await s.clickhouse.query(
            s.admin,
            "SELECT name FROM system.tables WHERE database = {db:String} AND engine = 'Merge'",
            {"db": clickhouse_database},
        )
        read_only = {str(row["name"]) for row in merged}  # their rows are those of the tables they read
        for table in tables:
            assert await writes(s, table, await s.identities.batch(acme), acme) is (table not in read_only), table

        assert await sweep_serving(s, tables, acme, globex) == []

        of_support = await s.clickhouse.query(
            s.admin,
            "SELECT name FROM system.tables WHERE database = {db:String} AND startsWith(name, {prefix:String})",
            {"db": clickhouse_database, "prefix": OF_SUPPORT},
        )
        assert of_support
        for table in (str(row["name"]) for row in of_support):
            for user in (await s.identities.reader(acme), await s.identities.batch(acme)):
                with pytest.raises(ClickHouseError) as refused:
                    await s.clickhouse.query(user, f"SELECT 1 FROM {identifier(table)}")  # noqa: S608 - from the catalog
                assert refused.value.code == ACCESS_DENIED, table
                assert not await writes(s, table, user, acme), table

        # The same sweep, once a migration has dropped a policy, and once it has made a table without the check.
        policy = f"{identifier(f'{clickhouse_database}_own_tenant')} ON {clickhouse_database}.forecast"
        await s.clickhouse.execute(s.admin, f"DROP ROW POLICY {policy}")
        await s.clickhouse.execute(s.admin, "ALTER TABLE snapshot_files DROP CONSTRAINT own_tenant")
        assert await sweep_serving(s, tables, acme, globex) == ["read forecast", "insert snapshot_files"]

    run_with_serving(scenario)
