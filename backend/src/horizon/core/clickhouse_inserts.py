"""Waits, before the migrations of a deploy, for what the projection workers that it stopped left running.

A stopped worker closes its connection, and ClickHouse goes on with an insert that it already has, for as long as the
batch profile allows (10 minutes). Such an insert must not land during a migration or beside the new version
(docs/04-operations/workers.md §4). So the migration Job takes the inserts into the projection workers' tables that
run when it starts, on every replica, and waits until those have ended. What begins later, or goes to another table,
is not waited for: other workers go on. It ends no query, and no query's text leaves the server, which picks the
table's name out of it.
"""

from __future__ import annotations

import asyncio
import time

from horizon.core.clickhouse import ClickHouse, Credentials, identifier

WAIT_SECONDS = 240.0  # the migration Job's deadline leaves the migrations their own time after it (infra/helm/horizon)
POLL_SECONDS = 1.0
# Every table that the queue `horizon-projection-load` writes: today, each one that holds rows of tenants.
PROJECTION_TABLES = (
    "demand_history",
    "forecast",
    "forecast_errors",
    "forecast_errors_by_code",
    "forecast_series",
    "forecast_series_by_code",
    "hierarchy_members",
    "history_series_by_code",
    "inventory_balance_snapshots",
    "inventory_balances",
    "inventory_policies",
    "plan_edits",
    "plan_edits_by_code",
    "plan_folds",
    "plan_folds_by_code",
    "snapshot_files",
)
# An insert whose table cannot be told counts as one of theirs.
_TARGET = r"(?i)INSERT\\s+INTO\\s+(?:TABLE\\s+)?(?:`?\\w+`?\\.)?`?(\\w+)`?"
# A replica that does not answer is an error, never an empty answer.
_RUNNING = f"""
SELECT query_id, elapsed FROM {{processes}}
WHERE query_kind = 'Insert' AND is_initial_query AND current_database = {{{{database:String}}}}
  AND (extract(query, '{_TARGET}') AS target) IN ('', {", ".join(f"'{table}'" for table in PROJECTION_TABLES)})
SETTINGS skip_unavailable_shards = 0"""  # noqa: S608 - names of this module only


class InsertsStillRunning(Exception):
    pass


async def _running(clickhouse: ClickHouse, admin: Credentials, cluster: str | None) -> dict[str, float]:
    """Each insert's id, and for how many seconds it has run."""
    processes = (
        "system.processes" if cluster is None else f"clusterAllReplicas({identifier(cluster)}, system.processes)"
    )
    rows = await clickhouse.query(
        admin,
        _RUNNING.format(processes=processes),
        {"database": clickhouse.database},
        in_database=False,  # before the first migration there is none
    )
    return {str(row["query_id"]): float(str(row["elapsed"])) for row in rows}


async def wait_for_inserts(
    clickhouse: ClickHouse, admin: Credentials, *, cluster: str | None = None, seconds: float = WAIT_SECONDS
) -> int:
    """Return once every insert into the projection workers' tables that runs now has ended, with how many there were.
    Raises `InsertsStillRunning` after `seconds`, and `ClickHouseError` when the server or a replica does not answer."""
    deadline = time.monotonic() + seconds
    first = await _running(clickhouse, admin, cluster)
    left = first
    while left:
        if time.monotonic() >= deadline:
            raise InsertsStillRunning(
                f"{len(left)} insert(s) of the projection workers still run after {seconds:.0f} s, "
                f"the longest for {max(left.values()):.0f} s"
            )
        await asyncio.sleep(POLL_SECONDS)
        running = await _running(clickhouse, admin, cluster)
        left = {query: elapsed for query, elapsed in running.items() if query in first}
    return len(first)
