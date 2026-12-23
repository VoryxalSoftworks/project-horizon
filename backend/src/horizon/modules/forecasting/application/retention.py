"""Projection retention (issue #281, 02-data-platform §4.4): delete the ClickHouse rows of runs planners no longer
see, one tenant at a time.

A run is pinned while it is its scope's published run, and for good once a plan is built on it (issue #29).
The pass deletes the projections of every other completed run that finished at least `GRACE` ago
(failed and cancelled runs never load any; a run
being loaded or just published is never touched, and a failed load can be re-driven within it), then the history
of the snapshots that no kept run uses: a month file that a kept snapshot shares stays.

Row policies do not limit deletes, so the rows go with the retention identity, and every statement names the
tenant (`tenant_id = {tenant}`), from the run records PostgreSQL holds in the tenant's context. Statements are
lightweight deletes of at most `CHUNK` runs, snapshots or files, run in the batch workload class. Partitions are
never dropped: they hold every tenant's rows. ClickHouse first, then PostgreSQL: a pass that stopped half way
deletes nothing new the next time and then records the runs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from horizon.core.clickhouse import ClickHouse, Credentials, Value
from horizon.core.schedules import put_due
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


def _chunks(values: Sequence[Value]) -> list[Sequence[Value]]:
    return [values[start : start + CHUNK] for start in range(0, len(values), CHUNK)]


async def prune_projections(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    retention: Credentials,
    context: TenantContext,
    *,
    now: datetime,
    actor: audit.Actor,
) -> Pruned:
    """Delete the projections of the tenant's runs that are not pinned and finished at least `GRACE` before
    `now`, and the history only they used; record and audit them. A repeat deletes nothing."""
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
    if not prunable:
        return Pruned(0, 0, 0)
    pruned_ids = {run.id for run in prunable}
    # A running run's snapshot is loaded once it completes; a failed or cancelled run holds no projections.
    holds = (RunStatus.COMPLETED, RunStatus.RUNNING)
    kept_snapshots = {
        run.snapshot_id for run in every if run.id not in pruned_ids and not run.pruned and run.status in holds
    }
    dropped_snapshots = sorted({run.snapshot_id for run in prunable} - kept_snapshots)
    kept_files = await _files(unit_of_work, context, kept_snapshots)
    dropped_files = sorted(await _files(unit_of_work, context, set(dropped_snapshots)) - kept_files)
    tenant = context.tenant_id
    for sql, values in (
        ("DELETE FROM forecast WHERE tenant_id = {tenant:UUID} AND run_id IN {ids:Array(UUID)}", sorted(pruned_ids)),
        (
            "DELETE FROM snapshot_files WHERE tenant_id = {tenant:UUID} AND snapshot_id IN {ids:Array(UUID)}",
            dropped_snapshots,
        ),
        ("DELETE FROM demand_history WHERE tenant_id = {tenant:UUID} AND source IN {ids:Array(String)}", dropped_files),
    ):
        for chunk in _chunks(values):
            await clickhouse.execute(retention, sql, {"tenant": tenant, "ids": chunk})
    pruned = Pruned(len(pruned_ids), len(dropped_snapshots), len(dropped_files))
    async with unit_of_work.transaction(context) as connection:
        await projections_table.record_pruned(connection, tenant, sorted(pruned_ids))
        details: dict[str, str | int | None] = {
            "runs": pruned.runs,
            "snapshots": pruned.snapshots,
            "history_files": pruned.history_files,
        }
        await audit.record(
            connection, tenant, actor, "projection.pruned", target=(PROJECTIONS, str(tenant)), details=details
        )
    return pruned


async def _files(unit_of_work: UnitOfWork, context: TenantContext, snapshots: set[UUID]) -> set[str]:
    """The month files (their SHA-256, the projections' `source`) of `snapshots`."""
    found: set[str] = set()
    for snapshot_id in sorted(snapshots):
        snapshot = await ingestion.get_snapshot(unit_of_work, context, snapshot_id)
        found.update(file.file.sha256 for file in snapshot.files)
    return found


async def enroll_retention(unit_of_work: UnitOfWork, context: TenantContext, *, now: datetime) -> datetime:
    """Make the tenant's weekly retention pass due at its next start, and return when. Safe to repeat."""
    due = next_weekly_start(now)
    async with unit_of_work.transaction(context) as connection:
        await put_due(connection, context.tenant_id, RETENTION_KIND, RETENTION_ITEM, due)
    return due
