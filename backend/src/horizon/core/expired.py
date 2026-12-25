"""What the retention passes of runs and plans share (issue #463, 02-data-platform §4.4).

PostgreSQL deletes first and lists what went; ClickHouse and the lake are emptied from that list, which stays open for
`SECOND_LOOK`, so a pass that stopped is finished by the next one, and what a late workflow wrote goes too.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import timedelta
from uuid import UUID

from horizon.core.clickhouse import ClickHouse, Credentials

# The longest life of a workflow's grant: nothing writes for a deleted run or plan after it. The database refuses to
# close a row earlier.
SECOND_LOOK = timedelta(days=7)
CHUNK = 100  # runs or plans emptied, closed and audited at a time


def chunks(ids: Sequence[UUID]) -> Iterable[Sequence[UUID]]:
    return (ids[start : start + CHUNK] for start in range(0, len(ids), CHUNK))


async def delete_rows(
    clickhouse: ClickHouse,
    reader: Credentials,
    retention: Credentials,
    tenant_id: UUID,
    tables: Sequence[str],
    column: str,
    ids: Sequence[UUID],
) -> dict[UUID, int]:
    """Delete the tenant's rows of `ids` from `tables`, and return how many each id had. Row policies do not limit
    deletes, so the statement names the tenant.

    One id at a time: the largest run has hundreds of millions of rows, the reader's queries get 10 seconds and
    a delete 10 minutes. An id without rows costs only the count, and that is the usual case: the projections pass
    deleted them."""
    found: dict[UUID, int] = {}
    for table in tables:
        count = f"SELECT count() AS n FROM {table} WHERE {column} = {{id:UUID}}"  # noqa: S608 - constants
        delete = f"DELETE FROM {table} WHERE tenant_id = {{tenant:UUID}} AND {column} = {{id:UUID}}"  # noqa: S608
        for one in ids:
            rows = int(str((await clickhouse.query(reader, count, {"id": one}))[0]["n"]))
            if rows:
                await clickhouse.execute(retention, delete, {"tenant": tenant_id, "id": one})
                found[one] = found.get(one, 0) + rows
    return found
