"""Projection retention (issue #281, 02-data-platform §4.4): delete the ClickHouse rows of runs planners no longer
see, one tenant at a time.

A run is pinned while it is its scope's published run, and for good once a plan is built on it (issue #29).
The pass deletes the projections of every other completed run that finished at least `GRACE` ago
(failed and cancelled runs never load any; a run
being loaded or just published is never touched, and a failed load can be re-driven within it).

Then the demand history. A snapshot is loaded when it is committed, whether or not a run uses it (issue #393). It
stays while it is the newest of its grain, or the newest that is loaded, which users browse; while a kept run uses it;
and for `GRACE` after its commit. Every other snapshot goes, also one that ingestion's own retention removed meanwhile,
and then every month file that no kept snapshot has: also files of a load that failed before it listed them.

And the stock balances (issue #489), which no run holds: a snapshot's stay while it is the newest of its grain, or the
newest that is loaded, and for `GRACE` after its commit.

What is there to delete comes from ClickHouse, read as the tenant's reader; what must stay comes from PostgreSQL, read
after it. A snapshot is committed before it is loaded, so PostgreSQL knows every snapshot that ClickHouse holds files
of, unless it was removed. What must stay is read again just before files are deleted: a snapshot committed meanwhile
may have a file with the same content as one that was to go.

Row policies do not limit deletes, so the rows go with the retention identity, and every statement names the
tenant (`tenant_id = {tenant}`) of the pass's context. Statements are lightweight deletes of at most `CHUNK` runs,
snapshots or files, run in the batch workload class. Partitions are never dropped: they hold every tenant's rows. A
snapshot's list of files goes before its rows, so that no reader takes what is left for all of it, and ClickHouse goes
before PostgreSQL: the next pass finishes one that stopped half way.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from horizon.core.clickhouse import ClickHouse, Credentials, Value
from horizon.core.ids import made_at
from horizon.core.schedules import enrol_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.domain.retention import GRACE, RETENTION_ITEM, RETENTION_KIND, next_weekly_start
from horizon.modules.forecasting.domain.runs import RunStatus
from horizon.modules.forecasting.infrastructure import projections_table, runs_table
from horizon.modules.ingestion import api as ingestion

CHUNK = 500  # runs, snapshots or files per delete
PROJECTIONS = "forecast_projections"  # the audit target type


@dataclass(frozen=True, slots=True)
class Pruned:
    runs: int
    snapshots: int
    history_files: int
    balances: int = 0  # the inventory snapshots whose balances went


def _chunks(values: Sequence[Value]) -> list[Sequence[Value]]:
    return [values[start : start + CHUNK] for start in range(0, len(values), CHUNK)]


async def prune_projections(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    reader: Credentials,
    retention: Credentials,
    context: TenantContext,
    *,
    now: datetime,
    actor: audit.Actor,
) -> Pruned:
    """Delete the projections of the tenant's runs that are not pinned and finished at least `GRACE` before
    `now`, and the history of the snapshots that nothing keeps; record and audit them. A repeat deletes nothing."""
    found = await _ids(clickhouse, reader, "SELECT DISTINCT snapshot_id AS id FROM snapshot_files")
    listed = {UUID(one) for one in found}
    stored = await _ids(clickhouse, reader, "SELECT DISTINCT source AS id FROM demand_history")
    async with unit_of_work.transaction(context) as connection:
        every = await runs_table.runs_for_retention(connection)
    prunable = [
        run
        for run in every
        if run.status is RunStatus.COMPLETED
        and not run.published
        and not run.pinned
        and not run.pruned
        and run.finished_at is not None
        and run.finished_at <= now - GRACE
    ]
    pruned_ids = {run.id for run in prunable}
    kept_snapshots = await _kept(unit_of_work, context, pruned_ids, listed, now)
    dropped_snapshots = sorted(one for one in listed - kept_snapshots if made_at(one) <= now - GRACE)
    dropped_files = stored - await _files(unit_of_work, context, kept_snapshots)
    # Removed from PostgreSQL within the grace: its files are only listed in ClickHouse.
    for chunk in _chunks(sorted(listed - kept_snapshots - set(dropped_snapshots))):
        sql = "SELECT DISTINCT source AS id FROM snapshot_files WHERE snapshot_id IN {ids:Array(UUID)}"
        dropped_files -= await _ids(clickhouse, reader, sql, {"ids": chunk})
    dropped_balances = await _replaced_balances(unit_of_work, clickhouse, reader, context, now)
    if not pruned_ids and not dropped_snapshots and not dropped_files and not dropped_balances:
        return Pruned(0, 0, 0)
    tenant = context.tenant_id
    for balances in ("inventory_balance_snapshots", "inventory_balances"):  # the list first, as with the history
        await _delete(clickhouse, retention, balances, "snapshot_id IN {ids:Array(UUID)}", tenant, dropped_balances)
    await _delete(
        clickhouse, retention, "inventory_policies", "run_id IN {ids:Array(UUID)}", tenant, sorted(pruned_ids)
    )
    for errors in ("forecast_errors", "forecast_errors_by_code"):  # a run's are in one of them
        await _delete(clickhouse, retention, errors, "run_id IN {ids:Array(UUID)}", tenant, sorted(pruned_ids))
    await _delete(clickhouse, retention, "forecast", "run_id IN {ids:Array(UUID)}", tenant, sorted(pruned_ids))
    await _delete(
        clickhouse, retention, "snapshot_files", "snapshot_id IN {ids:Array(UUID)}", tenant, dropped_snapshots
    )
    kept_snapshots = await _kept(unit_of_work, context, pruned_ids, listed, now)
    dropped_files -= await _files(unit_of_work, context, kept_snapshots)
    await _delete(
        clickhouse, retention, "demand_history", "source IN {ids:Array(String)}", tenant, sorted(dropped_files)
    )
    pruned = Pruned(len(pruned_ids), len(dropped_snapshots), len(dropped_files), len(dropped_balances))
    async with unit_of_work.transaction(context) as connection:
        await projections_table.record_pruned(connection, tenant, sorted(pruned_ids))
        details: dict[str, str | int | None] = {
            "runs": pruned.runs,
            "snapshots": pruned.snapshots,
            "history_files": pruned.history_files,
            "balances": pruned.balances,
        }
        await audit.record(
            connection, tenant, actor, "projection.pruned", target=(PROJECTIONS, str(tenant)), details=details
        )
    return pruned


async def _replaced_balances(
    unit_of_work: UnitOfWork, clickhouse: ClickHouse, reader: Credentials, context: TenantContext, now: datetime
) -> list[UUID]:
    """The inventory snapshots whose balances nothing needs any more, also those a failed load left."""
    listed = await _ids(clickhouse, reader, "SELECT snapshot_id AS id FROM inventory_balance_snapshots")
    held = listed | await _ids(clickhouse, reader, "SELECT DISTINCT snapshot_id AS id FROM inventory_balances")
    versions = await ingestion.list_inventory_versions(unit_of_work, context)
    kept = _newest(versions, set(map(UUID, listed)))
    return sorted(one for one in map(UUID, held) if one not in kept and made_at(one) <= now - GRACE)


async def _ids(
    clickhouse: ClickHouse, reader: Credentials, sql: str, params: dict[str, Value] | None = None
) -> set[str]:
    return {str(row["id"]) for row in await clickhouse.query(reader, sql, params)}


async def _delete(
    clickhouse: ClickHouse, retention: Credentials, table: str, condition: str, tenant: UUID, ids: Sequence[Value]
) -> None:
    sql = f"DELETE FROM {table} WHERE tenant_id = {{tenant:UUID}} AND {condition}"  # noqa: S608 - constants
    for chunk in _chunks(ids):
        await clickhouse.execute(retention, sql, {"tenant": tenant, "ids": chunk})


async def _kept(
    unit_of_work: UnitOfWork, context: TenantContext, pruned_runs: set[UUID], listed: set[UUID], now: datetime
) -> set[UUID]:
    """The snapshots whose history stays, as PostgreSQL knows them now."""
    versions = await ingestion.list_demand_snapshots(unit_of_work, context)
    async with unit_of_work.transaction(context) as connection:
        every = await runs_table.runs_for_retention(connection)
    # A running run's snapshot is loaded once it completes; a failed or cancelled run holds no projections.
    holds = (RunStatus.COMPLETED, RunStatus.RUNNING)
    kept = {run.snapshot_id for run in every if run.id not in pruned_runs and not run.pruned and run.status in holds}
    kept |= {version.id for version in versions if version.created_at > now - GRACE}
    return kept | _newest(versions, listed)


def _newest(versions: list[ingestion.SnapshotVersion], loaded: set[UUID]) -> set[UUID]:
    """The newest snapshot of each grain, and the newest that is loaded: the first may not be, and until it is, the one
    before it is all there is to read."""
    those_loaded = [version for version in versions if version.id in loaded]
    return {one.id for found in (versions, those_loaded) for one in ingestion.newest_of_each_grain(found)}


async def _files(unit_of_work: UnitOfWork, context: TenantContext, snapshots: set[UUID]) -> set[str]:
    """The month files (their SHA-256, the projections' `source`) of `snapshots`."""
    found: set[str] = set()
    for snapshot_id in sorted(snapshots):
        try:
            snapshot = await ingestion.get_snapshot(unit_of_work, context, snapshot_id)
        except ingestion.SnapshotNotFound:  # ingestion's retention removed it meanwhile
            continue
        found.update(file.file.sha256 for file in snapshot.files)
    return found


async def enroll_retention(unit_of_work: UnitOfWork, context: TenantContext, *, now: datetime) -> datetime:
    """Make the tenant's weekly retention pass due at its next start, and return when. Safe to repeat."""
    due = next_weekly_start(now)
    async with unit_of_work.transaction(context) as connection:
        await enrol_due(connection, context.tenant_id, RETENTION_KIND, RETENTION_ITEM, due)
    return due
