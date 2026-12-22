"""Active series (pricing-and-packaging §2, issue #113), counted from the run outputs in ClickHouse.

On day D, an active series is a series at the tenant's forecast level with demand above zero in the 24 months up
to D, or with an open forecast: a forecast period that has not ended by D. The forecast levels are the grains of
the scopes' published runs: each published run is counted against its own snapshot's demand history and its own
forecast, both of which its projection loaded before it was published. A series is the projections' `series_id`
(cityHash64 of the grain's keys, '' for a key the grain lacks), so a series two scopes share is counted once and
series at two grains are two series. A tenant with no published run has no forecast level yet: 0.

It imports nothing from the `ml` dependency group: the billing worker runs it, through `horizon.entrypoints.worker`.
"""

from __future__ import annotations

import calendar
from datetime import date

from horizon.core.clickhouse import ClickHouse, TenantIdentities
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.domain.schedules import period_start
from horizon.modules.forecasting.infrastructure import runs_table
from horizon.modules.ingestion import api as ingestion

DEMAND_MONTHS = 24

_ACTIVE_SERIES = """
SELECT uniqExact(series_id) AS active
FROM (
    SELECT series_id FROM demand_history
    WHERE source IN (SELECT source FROM snapshot_files WHERE snapshot_id IN {snapshots:Array(UUID)})
      AND period_start > {since:Date} AND period_start <= {day:Date} AND quantity > 0
    UNION ALL
    SELECT series_id FROM forecast
    WHERE run_id IN {runs:Array(UUID)}
      AND period_start >= arrayElement({open_from:Array(Date)}, indexOf({runs:Array(UUID)}, run_id))
)
"""


def months_before(day: date, months: int) -> date:
    """The same day `months` earlier, or the month's last day when it has no such day."""
    year, index = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(year, index + 1, min(day.day, calendar.monthrange(year, index + 1)[1]))


async def active_series(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    day: date,
) -> int:
    """The tenant's active series on `day`. Read as the tenant's ClickHouse reader, under its row policy."""
    async with unit_of_work.transaction(context) as connection:
        published = await runs_table.published_runs_of_tenant(connection)
    if not published:
        return 0
    open_from = []
    for run in published:  # a forecast period is open while it holds `day` or comes after it
        snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
        open_from.append(period_start(day, snapshot.grain.bucket))
    rows = await clickhouse.query(
        await identities.reader(context.tenant_id),
        _ACTIVE_SERIES,
        {
            "snapshots": sorted({run.snapshot_id for run in published}),
            "since": months_before(day, DEMAND_MONTHS),
            "day": day,
            "runs": [run.id for run in published],
            "open_from": open_from,
        },
    )
    return int(str(rows[0]["active"])) if rows else 0
