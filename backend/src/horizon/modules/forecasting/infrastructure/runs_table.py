"""The `forecasting.runs` and `forecasting.published_runs` tables (migration 9f2c4a7e1b60)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Integer,
    MetaData,
    RowMapping,
    Table,
    Text,
    Uuid,
    case,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.forecasting.domain.runs import RUN_LIFETIME, RunRecord, RunStatus
from horizon.modules.forecasting.infrastructure.pins_table import lock_pins, run_pins
from horizon.modules.forecasting.infrastructure.projections_table import pruned_projections

_metadata = MetaData(schema="forecasting")
runs = Table(
    "runs",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("scope", Text, nullable=False),
    Column("snapshot_id", Uuid, nullable=False),
    Column("as_of", Date, nullable=False),
    Column("horizon", Integer, nullable=False),
    Column("configuration", JSONB, nullable=False),
    Column("configuration_sha256", Text, nullable=False),
    Column("code_version", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("output_manifest_sha256", Text),
    Column("created_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("inventory_snapshot_id", Uuid),  # null for a run without one
    Column("requested_by", Text),
    Column("published_at", DateTime(timezone=True)),  # first published; it stays when superseded
    Column("error_code", Text),  # of a failed run (domain/runs.py, `RunFailure`)
)
published_runs = Table(
    "published_runs",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("scope", Text, primary_key=True),
    Column("run_id", Uuid, nullable=False),
    Column("published_at", DateTime(timezone=True)),
)


# A run's status as `RunRecord.seen_at` has it: one that still runs after its lifetime has failed.
current_status = case(
    ((runs.c.status == RunStatus.RUNNING.value) & (runs.c.created_at < func.now() - RUN_LIFETIME), "failed"),
    else_=runs.c.status,
)


async def insert_run(connection: AsyncConnection, tenant_id: UUID, run_id: UUID, values: dict[str, Any]) -> bool:
    """Insert the run unless one with its id exists, and say whether this did: the caller reads it back."""
    statement = insert(runs).values(tenant_id=tenant_id, id=run_id, **values)
    result = await connection.execute(statement.on_conflict_do_nothing(index_elements=["tenant_id", "id"]))
    return result.rowcount == 1


async def get_run(connection: AsyncConnection, run_id: UUID, *, lock: bool = False) -> RunRecord | None:
    query = select(runs).where(runs.c.id == run_id)
    row = (await connection.execute(query.with_for_update() if lock else query)).mappings().first()
    return None if row is None else record(row)


async def finish_run(
    connection: AsyncConnection,
    run_id: UUID,
    status: RunStatus,
    output_manifest_sha256: str | None = None,
    error_code: str | None = None,
) -> None:
    await connection.execute(
        update(runs)
        .where(runs.c.id == run_id)
        .values(
            status=status.value,
            output_manifest_sha256=output_manifest_sha256,
            error_code=error_code,
            finished_at=func.now(),
        )
    )


async def same_run(connection: AsyncConnection, values: dict[str, Any]) -> UUID | None:
    """A run of the same scope, snapshots, as-of date, horizon and configuration, if there is one."""
    query = select(runs.c.id).where(
        runs.c.scope == values["scope"],
        runs.c.snapshot_id == values["snapshot_id"],
        runs.c.inventory_snapshot_id.is_not_distinct_from(values["inventory_snapshot_id"]),
        runs.c.as_of == values["as_of"],
        runs.c.horizon == values["horizon"],
        runs.c.configuration_sha256 == values["configuration_sha256"],
        current_status.not_in(["failed", "cancelled"]),
    )
    found: UUID | None = (await connection.execute(query.limit(1))).scalar()
    return found


async def published_run_id(connection: AsyncConnection, scope: str, *, lock: bool = False) -> UUID | None:
    query = select(published_runs.c.run_id).where(published_runs.c.scope == scope)
    found: UUID | None = (await connection.execute(query.with_for_update() if lock else query)).scalar()
    return found


async def published_runs_of_tenant(connection: AsyncConnection) -> list[RunRecord]:
    """Every scope's published run, the tenant's under RLS, in scope order."""
    query = (
        select(runs)
        .join(published_runs, (published_runs.c.tenant_id == runs.c.tenant_id) & (published_runs.c.run_id == runs.c.id))
        .order_by(published_runs.c.scope)
    )
    return [record(row) for row in (await connection.execute(query)).mappings()]


@dataclass(frozen=True, slots=True)
class RetentionView:
    """What retention needs of a run: its snapshot and status, when it finished, whether planners see it or a plan is
    built on it."""

    id: UUID
    snapshot_id: UUID
    status: RunStatus
    finished_at: datetime | None
    published: bool
    pruned: bool
    pinned: bool


async def runs_for_retention(connection: AsyncConnection) -> list[RetentionView]:
    """Every run of the tenant (RLS), with whether it is published, whether its projections were pruned, and whether a
    plan is built on it. A plan being made from a run is waited for, so its pin is seen."""
    await lock_pins(connection)
    published = select(published_runs.c.run_id).where(published_runs.c.run_id == runs.c.id).exists()
    pruned = select(pruned_projections.c.run_id).where(pruned_projections.c.run_id == runs.c.id).exists()
    pinned = select(run_pins.c.run_id).where(run_pins.c.run_id == runs.c.id).exists()
    query = select(
        runs.c.id,
        runs.c.snapshot_id,
        current_status.label("status"),
        runs.c.finished_at,
        published.label("p"),
        pruned.label("x"),
        pinned.label("plan"),
    )
    return [
        RetentionView(
            row.id, row.snapshot_id, RunStatus(row.status), row.finished_at, bool(row.p), bool(row.x), bool(row.plan)
        )
        for row in await connection.execute(query.order_by(runs.c.id))
    ]


async def claim_pointer(connection: AsyncConnection, tenant_id: UUID, scope: str, run_id: UUID) -> bool:
    """Create the scope's pointer at `run_id` if it has none; whether this did."""
    statement = insert(published_runs).values(tenant_id=tenant_id, scope=scope, run_id=run_id)
    result = await connection.execute(statement.on_conflict_do_nothing(index_elements=["tenant_id", "scope"]))
    if result.rowcount == 1:
        await _published(connection, run_id)
    return result.rowcount == 1


async def _published(connection: AsyncConnection, run_id: UUID) -> None:
    """Record when the run first became its scope's published run."""
    await connection.execute(
        update(runs).where(runs.c.id == run_id).values(published_at=func.coalesce(runs.c.published_at, func.now()))
    )


async def move_pointer(connection: AsyncConnection, scope: str, run_id: UUID) -> None:
    # The outgoing run keeps the time it became published (a run published before `runs.published_at` has it
    # only on the pointer).
    await connection.execute(
        update(runs)
        .where(runs.c.id == published_runs.c.run_id, published_runs.c.scope == scope)
        .values(published_at=func.coalesce(runs.c.published_at, published_runs.c.published_at))
    )
    await connection.execute(
        update(published_runs).where(published_runs.c.scope == scope).values(run_id=run_id, published_at=func.now())
    )
    await _published(connection, run_id)


def record(row: RowMapping) -> RunRecord:
    as_of: date = row["as_of"]
    created: datetime = row["created_at"]
    return RunRecord(
        id=row["id"],
        scope=row["scope"],
        snapshot_id=row["snapshot_id"],
        as_of=as_of,
        horizon=row["horizon"],
        configuration=row["configuration"],
        configuration_sha256=row["configuration_sha256"],
        code_version=row["code_version"],
        status=RunStatus(row["status"]),
        output_manifest_sha256=row["output_manifest_sha256"],
        created_at=created,
        finished_at=row["finished_at"],
        inventory_snapshot_id=row["inventory_snapshot_id"],
        error_code=row["error_code"],
        requested_by=row["requested_by"],
    )
