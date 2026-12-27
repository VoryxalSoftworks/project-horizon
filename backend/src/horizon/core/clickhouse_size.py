"""About how many bytes a tenant has in ClickHouse (issue #319), without reading its data.

Tenants share a table's parts, so nothing says how many bytes are one tenant's. Each table's compressed bytes are
divided by rows: the tenant's part is its rows over the table's. All tenants together are the real total, and each has
the table's average compression: a good size to watch and to talk about, not one to charge by.

It runs as the tenant's reader, which sees the size of the tables it may read and counts its own rows only. The count
uses the primary key, which starts with `tenant_id`. The tables come from the server: a new one is counted too.
"""

from __future__ import annotations

from horizon.core.clickhouse import Serving, identifier
from horizon.core.tenancy import TenantContext

_TABLES = """
SELECT name, total_rows, total_bytes FROM system.tables
WHERE database = {db:String} AND engine LIKE '%MergeTree' ORDER BY name
"""


async def tenant_bytes(serving: Serving, context: TenantContext) -> dict[str, int]:
    """The tenant's part of each table it has rows in, in compressed bytes. Raises `ClickHouseError`."""
    found = {}
    for table in await serving.query(context, _TABLES, {"db": serving.clickhouse.database}):
        name, total = str(table["name"]), int(str(table["total_rows"]))
        if not total:
            continue
        sql = f"SELECT count() AS n FROM {identifier(name)} WHERE tenant_id = {{tenant:UUID}}"  # noqa: S608
        rows = int(str((await serving.query(context, sql, {"tenant": context.tenant_id}))[0]["n"]))
        if rows:  # rows that came after the table's total was read count as if they were all of it
            found[name] = int(str(table["total_bytes"])) * min(rows, total) // total
    return found
