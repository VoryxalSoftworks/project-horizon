"""Retention of demand snapshots (02-data-platform §6, issue #218).

After a batch commits a demand snapshot, its workflow runs `retain_demand_snapshots` for the tenant and that grain:

- **Versions.** The newest `KEEP` versions of the grain stay, and so does every version a forecast run references.
  Older ones are removed, at most `MAX_REMOVED` per commit, so a backlog clears over the next commits. The rows
  go through the database's function `ingestion.remove_demand_snapshots`: the rule lives there, and the worker
  may not delete snapshot rows itself. It runs under the grain's lock, the one a commit takes, and each removal
  is an audit event in the same transaction.
- **Their files.** The function returns the files that no remaining snapshot lists; they are deleted after the
  transaction commits. A file a newer snapshot shares stays.
- **Files no snapshot lists** (an attempt that lost a race, or a crash between the database and the lake): at
  most once a day per tenant (`SWEEP_EVERY`), each attempt's prefix under `curated/demand_history/` whose id is
  not a snapshot and whose uuid7 time is older than `ORPHAN_AGE` loses the keys that no snapshot lists. A commit
  attempt lasts at most 15 minutes (`STAGE_TIMEOUT`), so none can still record such a prefix.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from opentelemetry import metrics

from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.ingestion.domain.errors import BatchNotFound
from horizon.modules.ingestion.infrastructure import snapshot_tables, tables

logger = logging.getLogger("horizon.ingestion")

KEEP = 26  # newest versions per tenant and grain (02-data-platform §6); the database refuses fewer
MAX_REMOVED = 50  # versions per commit
ORPHAN_AGE = timedelta(hours=24)  # far beyond a commit attempt's 15 minutes
SWEEP_EVERY = timedelta(days=1)
SWEEP_LEASE = timedelta(minutes=30)  # beyond the activity's 15 minutes: a failed sweep is taken again after it
MAX_SWEPT = 5_000  # files deleted per sweep
CHUNK = 1_000  # ids or keys per database query
DEMAND = snapshot_tables.DEMAND
_ATTEMPT = re.compile(r"snapshot=([0-9a-f-]{36})/")
_meter = metrics.get_meter("horizon.ingestion")
_snapshots_removed = _meter.create_counter(
    "horizon.ingestion.snapshots_removed", description="Demand snapshots removed"
)
_files_removed = _meter.create_counter("horizon.ingestion.files_removed", description="Snapshot files deleted")


@dataclass(frozen=True, slots=True)
class Retained:
    snapshots: int  # versions removed
    files: int  # their files deleted
    orphans: int  # files no snapshot listed, deleted by the sweep


async def retain_demand_snapshots(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    batch_id: UUID,
    *,
    actor: Actor,
    now: datetime | None = None,
) -> Retained:
    """Apply the retention to the grain of the snapshot the batch made. A batch that made none (inventory, master
    data) changes nothing, nor does a retry once its snapshot is gone."""
    now = now or datetime.now(UTC)
    async with unit_of_work.transaction(context) as conn:
        batch = await tables.read_batch(conn, batch_id)
        if batch is None:
            raise BatchNotFound("no such batch")
        if batch.dataset != DEMAND.contract.name or batch.snapshot_id is None:
            return Retained(0, 0, 0)
        snapshot = await snapshot_tables.read_snapshot(conn, DEMAND, batch.snapshot_id)
        if snapshot is None:
            return Retained(0, 0, 0)
        removed = await snapshot_tables.remove_old_demand_snapshots(
            conn, snapshot.grain, keep=KEEP, max_removed=MAX_REMOVED
        )
        for gone in removed:
            details = {"version": gone.version, "files": len(gone.keys)}
            await record(
                conn,
                context.tenant_id,
                actor,
                "demand_snapshot.removed",
                target=("demand_snapshot", gone.snapshot_id),
                details=details,
            )
    _snapshots_removed.add(len(removed))
    lake = TenantLake(storage, context)
    keys = [key for gone in removed for key in gone.keys]
    # A failure here leaves these files unlisted under a prefix that is no snapshot: the sweep deletes them.
    await lake.delete_keys(keys)
    _files_removed.add(len(keys))
    orphans = await sweep_orphans(unit_of_work, lake, context, now=now)
    if removed or orphans:
        logger.info(
            "demand snapshots retained", extra={"removed": len(removed), "files": len(keys), "orphans": orphans}
        )
    return Retained(len(removed), len(keys), orphans)


async def sweep_orphans(unit_of_work: UnitOfWork, lake: TenantLake, context: TenantContext, *, now: datetime) -> int:
    """Delete the tenant's demand files that no snapshot lists, in prefixes of attempts older than `ORPHAN_AGE`
    that are not snapshots; at most once per `SWEEP_EVERY`. Returns how many files it deleted.

    One listing of the dataset: a removed version's prefix keeps the files newer versions share, so such prefixes
    stay for as long as those versions, and a sweep that walked prefixes would revisit them every day."""
    async with unit_of_work.transaction(context) as conn:
        if not await snapshot_tables.claim_sweep(conn, context.tenant_id, now, SWEEP_EVERY, SWEEP_LEASE):
            return 0
    by_attempt: dict[UUID, list[str]] = {}
    for key in await lake.list_keys(lake.layout.curated_dataset(DEMAND.contract.name)):
        found = _ATTEMPT.search(key)
        if found is None:
            continue
        attempt = UUID(found.group(1))
        if attempt.version == 7 and created_at(attempt) < now - ORPHAN_AGE:  # noqa: PLR2004 - uuid7 only
            by_attempt.setdefault(attempt, []).append(key)
    unlisted: list[str] = []
    attempts = sorted(by_attempt)
    for start in range(0, len(attempts), CHUNK):
        chunk = attempts[start : start + CHUNK]
        async with unit_of_work.transaction(context) as conn:
            snapshots = await snapshot_tables.existing_snapshot_ids(conn, DEMAND, context.tenant_id, chunk)
        candidates = [key for attempt in chunk if attempt not in snapshots for key in by_attempt[attempt]]
        for first in range(0, len(candidates), CHUNK):
            keys = candidates[first : first + CHUNK]
            async with unit_of_work.transaction(context) as conn:
                listed = await snapshot_tables.listed_keys(conn, DEMAND, context.tenant_id, keys)
            unlisted.extend(key for key in keys if key not in listed)
    doomed = unlisted[:MAX_SWEPT]
    await lake.delete_keys(doomed)
    _files_removed.add(len(doomed))
    # More than one sweep's worth: the next commit carries on, instead of a day later.
    swept_at = now - SWEEP_EVERY if len(unlisted) > MAX_SWEPT else now
    async with unit_of_work.transaction(context) as conn:
        await snapshot_tables.end_sweep(conn, context.tenant_id, swept_at)
    return len(doomed)


def created_at(attempt: UUID) -> datetime:
    """When a uuid7 was made: its first 48 bits are Unix milliseconds."""
    return datetime.fromtimestamp((attempt.int >> 80) / 1000, tz=UTC)
