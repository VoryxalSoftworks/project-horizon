"""Delete a tenant's rows from every ClickHouse table (issue #462, ADR-0028).

Nothing in ClickHouse stops a wrong delete: row policies do not limit deletes. `_delete` is the one place that sends
one, always for the tenant of the `TenantContext`. It runs as the administrator, which only jobs hold: a user made for
it would have a password that every runtime could derive (08-multi-tenancy-and-security §4.3).

The tables come from the server, so a new one is erased with nothing to add. A table that is neither a MergeTree with a
`tenant_id` nor one that holds no rows of its own is refused: nobody said what it is.

`DELETE` only marks rows, and one setting shows them again. `APPLY DELETED MASK` rewrites the parts without them, and
every count here also counts marked rows.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from horizon.core.clickhouse import (
    ClickHouse,
    ClickHouseError,
    Credentials,
    TenantIdentities,
    batch_name,
    identifier,
    reader_name,
)
from horizon.core.tenancy import TenantContext

NO_TENANT = frozenset({"schema_migrations"})  # which migrations ran
NOT_THE_TENANTS_OWN = frozenset({"support_keys"})  # erased as the others, and closed to the tenant's own user
_TABLES = """
SELECT t.name AS name, t.engine AS engine, (t.database, t.name) IN
    (SELECT database, table FROM system.columns WHERE name = 'tenant_id' AND type = 'UUID') AS keyed
FROM system.tables t WHERE t.database = {db:String} ORDER BY name
"""
_STATEMENT_SECONDS = 3600.0  # a table's rows of the largest tenant; a longer one goes on in the server
_WAIT = {"lightweight_deletes_sync": 2, "mutations_sync": 2}  # return once every replica has done it


class UnknownTable(ClickHouseError):
    """A table that may hold a tenant's rows in a way this module does not know."""

    def __init__(self, table: str) -> None:
        super().__init__(0, f"no rule says how to erase a tenant from the table {table}")


async def tenant_tables(clickhouse: ClickHouse, admin: Credentials) -> list[str]:
    """The tables with rows of tenants. Raises `UnknownTable`."""
    found = []
    for row in await clickhouse.query(admin, _TABLES, {"db": clickhouse.database}):
        name, engine = str(row["name"]), str(row["engine"])
        if name in NO_TENANT or engine in ("Merge", "View"):  # these read others
            continue
        if not engine.endswith("MergeTree") or not int(str(row["keyed"])):
            raise UnknownTable(name)
        found.append(name)
    return found


async def count_rows(clickhouse: ClickHouse, admin: Credentials, context: TenantContext) -> dict[str, int]:
    """How many rows of the tenant each table has, marked ones too."""
    return {table: await _count(clickhouse, admin, context, table) for table in await tenant_tables(clickhouse, admin)}


async def erase_rows(
    clickhouse: ClickHouse, admin: Credentials, context: TenantContext, before_each: Callable[[], Awaitable[None]]
) -> dict[str, int]:
    """Delete the tenant's rows for good, one table at a time, and return how many each had. `before_each` runs before
    each table that has any, and stops the erasure by raising. Safe to repeat."""
    erased = {}
    for table, rows in (await count_rows(clickhouse, admin, context)).items():
        if rows:
            await before_each()
            await _delete(clickhouse, admin, context, table)
            erased[table] = rows
    return erased


async def _count(clickhouse: ClickHouse, admin: Credentials, context: TenantContext, table: str) -> int:
    sql = f"SELECT count() AS n FROM {identifier(table)} WHERE tenant_id = {{tenant:UUID}}"  # noqa: S608
    rows = await clickhouse.query(admin, f"{sql} SETTINGS apply_deleted_mask = 0", {"tenant": context.tenant_id})
    return int(str(rows[0]["n"]))


async def _delete(clickhouse: ClickHouse, admin: Credentials, context: TenantContext, table: str) -> None:
    name = identifier(table)
    where = "WHERE tenant_id = {tenant:UUID}"
    tenant = {"tenant": context.tenant_id}
    await clickhouse.execute(admin, f"DELETE FROM {name} {where}", tenant, _WAIT, seconds=_STATEMENT_SECONDS)  # noqa: S608
    await clickhouse.execute(admin, f"ALTER TABLE {name} APPLY DELETED MASK", None, _WAIT, seconds=_STATEMENT_SECONDS)


async def end_loads(clickhouse: ClickHouse, admin: Credentials, context: TenantContext) -> None:
    """Drop the tenant's loading user, so that no late workflow inserts a row."""
    user = identifier(batch_name(context.tenant_id))
    await clickhouse.execute(admin, f"DROP USER IF EXISTS {user}", in_database=False)


async def end_reads(clickhouse: ClickHouse, admin: Credentials, context: TenantContext) -> None:
    """Drop the tenant's reading user: the last thing here that names it. `check_sight` needs it until then."""
    user = identifier(reader_name(context.tenant_id))
    await clickhouse.execute(admin, f"DROP USER IF EXISTS {user}", in_database=False)


async def check_sight(
    clickhouse: ClickHouse, admin: Credentials, identities: TenantIdentities, context: TenantContext
) -> None:
    """Refuse when the administrator counts no row where the tenant's own user sees one: a server can be set to hide
    rows from users that no row policy names, and an erasure would then find nothing and say that all is gone."""
    reader = await identities.reader(context.tenant_id)
    for table, rows in (await count_rows(clickhouse, admin, context)).items():
        if table in NOT_THE_TENANTS_OWN:
            continue
        if not rows and await clickhouse.query(reader, f"SELECT 1 AS n FROM {identifier(table)} LIMIT 1"):  # noqa: S608
            raise ClickHouseError(0, f"the administrator does not see the rows of {table}")
