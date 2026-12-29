"""Retention of forecast runs (issue #463, 02-data-platform §4.4 and §6): 400 days after a run ended, it goes from
PostgreSQL, ClickHouse and the lake, unless something holds it.

The rule is `forecasting.runs_past_retention()` in the database, and `forecasting.expire_runs` applies it: this code
names no run and no date. It deletes the runs' rows and lists them in `forecasting.expired_runs`, in the transaction
that audits them, so from then on nobody can see, publish or pin one. Then each listed run is emptied in ClickHouse and
the lake, until a look at least `SECOND_LOOK` later finds nothing. A pass that stops is finished by its retry, or by the
next week's.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from horizon.core.clickhouse import ClickHouse, Credentials
from horizon.core.expired import chunks, delete_rows
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.schedules import enrol_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.domain.run_retention import (
    MAX_RUNS,
    RUN_RETENTION_AT,
    RUN_RETENTION_ITEM,
    RUN_RETENTION_KIND,
)
from horizon.modules.forecasting.infrastructure import expired_runs_table
from horizon.modules.forecasting.infrastructure.expired_runs_table import PastRun

TABLES = (
    "forecast",
    "forecast_errors",
    "forecast_errors_by_code",
    "forecast_series",
    "forecast_series_by_code",
    "history_series_by_code",
    "inventory_policies",
)
RUNS = "forecast_runs"  # the audit target type


@dataclass(frozen=True, slots=True)
class Expired:
    runs: int  # deleted by this pass
    waiting: int  # due, for the next one


async def expire_runs(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    reader: Credentials,
    retention: Credentials,
    context: TenantContext,
    *,
    clock: datetime,
    actor: audit.Actor,
    max_runs: int = MAX_RUNS,
) -> Expired:
    """One pass. `clock` is this process's: the database refuses one that is a day away from its own."""
    tenant = context.tenant_id
    async with unit_of_work.transaction(context) as connection:
        expired = Expired(*await expired_runs_table.expire_runs(connection, max_runs, clock))
        details: dict[str, str | int | None] = {"runs": expired.runs, "waiting": expired.waiting}
        await audit.record(
            connection, tenant, actor, "forecast_run.expired", target=(RUNS, str(tenant)), details=details
        )
        left = await expired_runs_table.open_runs(connection)
    lake = TenantLake(storage, context)
    for chunk in chunks(left):
        rows = await delete_rows(clickhouse, reader, retention, tenant, TABLES, "run_id", chunk)
        files = {run_id: await _delete_files(lake, run_id) for run_id in chunk}
        await _finish(unit_of_work, context, chunk, rows, files, actor)
    return expired


async def _delete_files(lake: TenantLake, run_id: UUID) -> int:
    keys = await lake.list_keys(lake.layout.forecast_run(run_id))
    await lake.delete_keys(keys)
    return len(keys)


async def _finish(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    run_ids: Sequence[UUID],
    rows: dict[UUID, int],
    files: dict[UUID, int],
    actor: audit.Actor,
) -> None:
    """Close the runs that had nothing left, and audit what the others had."""
    emptied = [run_id for run_id in run_ids if rows.get(run_id) or files[run_id]]
    async with unit_of_work.transaction(context) as connection:
        closed = await expired_runs_table.close_runs(connection, [one for one in run_ids if one not in emptied])
        if not emptied and not closed:
            return
        details: dict[str, str | int | None] = {
            "runs": len(emptied),
            "clickhouse_rows": sum(rows.values()),
            "files": sum(files.values()),
            "closed": closed,
        }
        target = (RUNS, str(context.tenant_id))
        await audit.record(connection, context.tenant_id, actor, "forecast_run.purged", target=target, details=details)


async def preview_runs(unit_of_work: UnitOfWork, context: TenantContext) -> list[PastRun]:
    """The runs past their retention, by the rule the pass applies, with what holds each. Deletes nothing."""
    async with unit_of_work.transaction(context) as connection:
        return await expired_runs_table.runs_past_retention(connection)


async def enroll_run_retention(unit_of_work: UnitOfWork, context: TenantContext, *, now: datetime) -> datetime:
    """Make the tenant's weekly pass due at its next start, and return when. Safe to repeat."""
    due = RUN_RETENTION_AT.next_after(now)
    async with unit_of_work.transaction(context) as connection:
        await enrol_due(connection, context.tenant_id, RUN_RETENTION_KIND, RUN_RETENTION_ITEM, due)
    return due
