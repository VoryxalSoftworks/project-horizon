"""The `forecasting.run_starts` table (migration 6d2f8b4c1e97) and the count of a tenant's runs that did not end."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, Table, Uuid, delete, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.forecasting.domain.runs import RUN_LIFETIME, RunStatus
from horizon.modules.forecasting.infrastructure.runs_table import runs

run_starts = Table(
    "run_starts",
    MetaData(schema="forecasting"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("run_id", Uuid, primary_key=True),
    Column("requested_at", DateTime(timezone=True)),
    Column("ended_at", DateTime(timezone=True)),  # only of a run that failed before it was registered
)
_LOCK_WAIT = text("SELECT set_config('lock_timeout', :wait, true)")
_LOCK_NOT_AVAILABLE = "55P03"


async def lock_starts(connection: AsyncConnection, tenant_id: UUID, wait: timedelta) -> bool:
    """Hold the tenant's starts until the transaction ends, so that they are counted one after the other. False when
    another start still holds them after `wait`: the transaction is then of no use."""
    before = (await connection.execute(text("SELECT current_setting('lock_timeout')"))).scalar_one()
    await connection.execute(_LOCK_WAIT, {"wait": f"{int(wait.total_seconds() * 1000)}ms"})
    key = func.hashtextextended(f"forecasting.run_starts:{tenant_id}", 0)
    try:
        await connection.execute(select(func.pg_advisory_xact_lock(key)))
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
            return False
        raise
    await connection.execute(_LOCK_WAIT, {"wait": before})
    return True


async def lock_run(connection: AsyncConnection, tenant_id: UUID, run_id: UUID) -> None:
    """Hold the run until the transaction ends. Registering it and ending it each take this lock: a run that has no row
    yet has none to lock."""
    key = func.hashtextextended(f"forecasting.runs:{tenant_id}:{run_id}", 0)
    await connection.execute(select(func.pg_advisory_xact_lock(key)))


async def was_started(connection: AsyncConnection, run_id: UUID) -> bool:
    found = select(
        or_(
            exists().where(run_starts.c.run_id == run_id),
            exists().where(runs.c.id == run_id),
        )
    )
    return bool((await connection.execute(found)).scalar_one())


async def start_ended(connection: AsyncConnection, run_id: UUID) -> bool | None:
    """Whether the run ended before a worker registered it; None for one that has no start here."""
    query = select(run_starts.c.ended_at.is_not(None)).where(run_starts.c.run_id == run_id)
    found: bool | None = (await connection.execute(query)).scalar_one_or_none()
    return found


async def unfinished_runs(connection: AsyncConnection) -> int:
    """The tenant's runs that did not end (RLS): the registered ones that still run, and those asked for that no worker
    registered yet. Neither is counted past the lifetime of a run, after which nobody can work on it."""
    alive = func.now() - RUN_LIFETIME
    registered = (
        select(func.count())
        .select_from(runs)
        .where(runs.c.status == RunStatus.RUNNING.value, runs.c.created_at >= alive)
        .scalar_subquery()
    )
    asked_for = (
        select(func.count())
        .select_from(run_starts)
        .where(
            run_starts.c.ended_at.is_(None),
            run_starts.c.requested_at >= alive,
            ~exists().where(runs.c.tenant_id == run_starts.c.tenant_id, runs.c.id == run_starts.c.run_id),
        )
        .scalar_subquery()
    )
    return int((await connection.execute(select(registered + asked_for))).scalar_one())


async def add_start(connection: AsyncConnection, tenant_id: UUID, run_id: UUID) -> None:
    await connection.execute(insert(run_starts).values(tenant_id=tenant_id, run_id=run_id))


async def drop_start(connection: AsyncConnection, run_id: UUID) -> None:
    await connection.execute(delete(run_starts).where(run_starts.c.run_id == run_id))


async def end_start(connection: AsyncConnection, tenant_id: UUID, run_id: UUID) -> None:
    """Free the place of a run that nobody registered. An insert, not an update: it waits for a start whose transaction
    has not committed yet, which an update would not see."""
    ended = insert(run_starts).values(tenant_id=tenant_id, run_id=run_id, ended_at=func.now())
    await connection.execute(
        ended.on_conflict_do_update(index_elements=["tenant_id", "run_id"], set_={"ended_at": func.now()})
    )


async def forget_starts(connection: AsyncConnection, kept: timedelta) -> None:
    """Delete the tenant's starts older than `kept`."""
    await connection.execute(delete(run_starts).where(run_starts.c.requested_at < func.now() - kept))
