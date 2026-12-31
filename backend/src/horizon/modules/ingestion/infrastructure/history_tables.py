"""The tables of data quality against what the tenant has, and of readiness (migration 20261213_0100_dq_history),
each read and written inside a tenant transaction: RLS keeps every call to the bound tenant's rows."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date
from typing import cast
from uuid import UUID

from sqlalchemy import BigInteger, Column, Date, DateTime, RowMapping, Table, Text, Uuid, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import Bucket, Grain
from horizon.modules.ingestion.domain.history import VOLUME_BATCHES, BatchProfile, superseded
from horizon.modules.ingestion.domain.quality import Severity
from horizon.modules.ingestion.domain.readiness import ReadinessStats
from horizon.modules.ingestion.domain.uploads import BatchStatus
from horizon.modules.ingestion.infrastructure.snapshot_tables import DEMAND, STORES
from horizon.modules.ingestion.infrastructure.tables import batches, metadata

dq_settings = Table(
    "dq_settings",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("referential_integrity", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

dq_batch_profiles = Table(
    "dq_batch_profiles",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("batch_id", Uuid, primary_key=True),
    Column("dataset", Text, nullable=False),
    Column("grain", JSONB(none_as_null=True)),
    Column("rows", BigInteger, nullable=False),
    Column("first_period", Date),
    Column("last_period", Date),
    Column("period_totals", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

dq_readiness = Table(
    "dq_readiness",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("snapshot_id", Uuid, primary_key=True),
    Column("first_period", Date),
    Column("last_period", Date),
    Column("series", BigInteger, nullable=False),
    Column("periods", BigInteger, nullable=False),
    Column("missing", BigInteger, nullable=False),
    Column("items_with_history", BigInteger, nullable=False),
    Column("active_items", BigInteger, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)


@dataclass(frozen=True, slots=True)
class SnapshotReadiness:
    snapshot_id: UUID
    grain: Grain
    version: int
    stats: ReadinessStats


async def read_severity(conn: AsyncConnection) -> Severity:
    """How the tenant's unknown codes count; a warning until it says otherwise."""
    found = (await conn.execute(select(dq_settings.c.referential_integrity))).scalar_one_or_none()
    return Severity.WARNING if found is None else Severity(found)


async def write_severity(conn: AsyncConnection, tenant_id: UUID, severity: Severity) -> bool:
    """Whether this changed it."""
    if await read_severity(conn) is severity:
        return False
    statement = insert(dq_settings).values(tenant_id=tenant_id, referential_integrity=severity.value)
    changes = {"referential_integrity": severity.value, "updated_at": func.now()}
    await conn.execute(statement.on_conflict_do_update(index_elements=["tenant_id"], set_=changes))
    return True


async def insert_profile(
    conn: AsyncConnection, tenant_id: UUID, batch_id: UUID, dataset: str, grain: Grain | None, profile: BatchProfile
) -> None:
    await conn.execute(
        insert(dq_batch_profiles).values(
            tenant_id=tenant_id,
            batch_id=batch_id,
            dataset=dataset,
            grain=None if grain is None else _grain_json(grain),
            rows=profile.rows,
            first_period=profile.first_period,
            last_period=profile.last_period,
            period_totals={day.isoformat(): total for day, total in profile.totals.items()},
        )
    )


async def read_history(
    conn: AsyncConnection, dataset: str, grain: Grain | None, *, since: date | None
) -> list[BatchProfile]:
    """The committed batches of a dataset and grain that the comparisons need, the oldest first: the last ones,
    for their volume, and those with periods from `since` on. Totals are read only of the batches that newer
    ones did not replace. Fact batches are ordered by snapshot version, the order they were merged in;
    `finished_at` is only the start of that transaction."""
    profiles = dq_batch_profiles.c
    source = dq_batch_profiles.join(batches, batches.c.id == profiles.batch_id)
    newest_first = [batches.c.finished_at.desc(), batches.c.id.desc()]
    store = STORES.get(dataset)  # master data makes no snapshot
    if store is not None:
        source = source.outerjoin(store.snapshots, store.snapshots.c.batch_id == profiles.batch_id)
        newest_first.insert(0, store.snapshots.c.version.desc())
    position = func.row_number().over(order_by=newest_first)
    committed = (
        select(
            profiles.batch_id,
            profiles.rows,
            profiles.first_period,
            profiles.last_period,
            position.label("position"),
        )
        .select_from(source)
        .where(
            batches.c.status == BatchStatus.COMMITTED.value,
            profiles.dataset == dataset,
            profiles.grain.is_(None) if grain is None else profiles.grain == _grain_json(grain),
        )
        .subquery()
    )
    wanted = committed.c.position <= VOLUME_BATCHES
    if since is not None:
        wanted = or_(wanted, committed.c.last_period >= since)
    found = (await conn.execute(select(committed).where(wanted).order_by(committed.c.position))).mappings().all()
    totals = {} if since is None else await _read_totals(conn, _still_current(found, since), since)
    return [
        BatchProfile(row["rows"], row["first_period"], row["last_period"], totals.get(row["batch_id"], {}))
        for row in reversed(found)
    ]


def _still_current(newest_first: Sequence[RowMapping], since: date) -> list[UUID]:
    dated = [row for row in newest_first if row["first_period"] is not None]
    replaced = superseded([(row["first_period"], row["last_period"]) for row in dated], since=since)
    return [row["batch_id"] for row, gone in zip(dated, replaced, strict=True) if not gone]


async def _read_totals(conn: AsyncConnection, batch_ids: list[UUID], since: date) -> dict[UUID, dict[date, float]]:
    profiles = dq_batch_profiles.c
    query = select(profiles.batch_id, profiles.period_totals).where(profiles.batch_id.in_(batch_ids))
    return {
        row["batch_id"]: {
            day: total for text, total in row["period_totals"].items() if (day := date.fromisoformat(text)) >= since
        }
        for row in (await conn.execute(query)).mappings()
    }


async def insert_readiness(conn: AsyncConnection, tenant_id: UUID, snapshot_id: UUID, stats: ReadinessStats) -> None:
    """A repeated attempt changes nothing."""
    statement = insert(dq_readiness).values(tenant_id=tenant_id, snapshot_id=snapshot_id, **asdict(stats))
    await conn.execute(statement.on_conflict_do_nothing())


async def has_readiness(conn: AsyncConnection, snapshot_id: UUID) -> bool:
    query = select(dq_readiness.c.snapshot_id).where(dq_readiness.c.snapshot_id == snapshot_id)
    return (await conn.execute(query)).first() is not None


async def read_series_count(conn: AsyncConnection, snapshot_id: UUID) -> int | None:
    query = select(dq_readiness.c.series).where(dq_readiness.c.snapshot_id == snapshot_id)
    found: int | None = (await conn.execute(query)).scalar_one_or_none()
    return found


async def latest_readiness(conn: AsyncConnection) -> list[SnapshotReadiness]:
    """The newest profiled snapshot of each grain, the grain committed last first."""
    snapshots = DEMAND.snapshots.c
    newest = (
        select(dq_readiness, snapshots.grain, snapshots.version, snapshots.created_at.label("committed_at"))
        .select_from(dq_readiness.join(DEMAND.snapshots, snapshots.id == dq_readiness.c.snapshot_id))
        .distinct(snapshots.grain)
        .order_by(snapshots.grain, snapshots.version.desc())
        .subquery()
    )
    rows = (await conn.execute(select(newest).order_by(newest.c.committed_at.desc()))).mappings()
    return [
        SnapshotReadiness(
            snapshot_id=row["snapshot_id"],
            grain=Grain(frozenset(cast(list[str], row["grain"]["keys"])), cast(Bucket, row["grain"]["bucket"])),
            version=row["version"],
            stats=ReadinessStats(**{name: row[name] for name in ReadinessStats.__dataclass_fields__}),
        )
        for row in rows
    ]


def _grain_json(grain: Grain) -> dict[str, object]:
    """One form per grain, so the database compares grains by value (as in the snapshot tables)."""
    return {"keys": sorted(grain.keys), "bucket": grain.bucket}
