"""`inventory.policy_simulations` (migration c3f81d6a9e27). Every function runs inside a tenant transaction."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    DateTime,
    MetaData,
    RowMapping,
    Table,
    Text,
    Uuid,
    func,
    insert,
    literal_column,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.inventory.domain.simulations import (
    GroupResult,
    PolicyChange,
    PolicyResult,
    Scope,
    Simulation,
    SimulationStatus,
    SimulationSummary,
)

simulations = Table(
    "policy_simulations",
    MetaData(schema="inventory"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("run_id", Uuid, nullable=False),
    Column("scope", JSONB, nullable=False),
    Column("changes", JSONB, nullable=False),
    Column("status", Text, nullable=False),
    Column("error_code", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("created_by", Text, nullable=False),
    Column("attempt", Uuid),
    Column("finished_at", DateTime(timezone=True)),
    Column("method", Text),
    Column("skipped", JSONB),
    Column("groups", JSONB),
)
_RUNNING = simulations.c.status == literal_column("'running'")
_SUMMARY = [
    simulations.c[name]
    for name in ("id", "run_id", "scope", "changes", "status", "error_code", "created_at", "created_by", "finished_at")
]


async def lock_simulations(connection: AsyncConnection, tenant_id: UUID) -> None:
    """One request of the tenant at a time, until this transaction ends."""
    key = f"inventory.policy_simulations:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def insert_simulation(
    connection: AsyncConnection,
    tenant_id: UUID,
    id_: UUID,
    run_id: UUID,
    scope: Scope,
    changes: Sequence[PolicyChange],
    by: str,
) -> Simulation:
    values = {"scope": asdict(scope), "changes": [asdict(change) for change in changes], "created_by": by}
    statement = insert(simulations).values(tenant_id=tenant_id, id=id_, run_id=run_id, **values)
    return _simulation((await connection.execute(statement.returning(*simulations.c))).mappings().one())


async def get_simulation(connection: AsyncConnection, id_: UUID) -> Simulation | None:
    row = (await connection.execute(select(simulations).where(simulations.c.id == id_))).mappings().first()
    return None if row is None else _simulation(row)


async def list_simulations(connection: AsyncConnection, page: PageParams) -> tuple[list[SimulationSummary], str | None]:
    """The newest first, without what they found."""
    rows, cursor = await paginate(
        connection,
        select(*_SUMMARY),
        [simulations.c.id],  # time-ordered (uuid7), and the primary key has this order
        page,
        query_id=query_digest("policy-simulations"),
        descending=True,
    )
    return [SimulationSummary(**_facts(row._mapping)) for row in rows], cursor


async def running_simulation(connection: AsyncConnection) -> UUID | None:
    found: UUID | None = (await connection.execute(select(simulations.c.id).where(_RUNNING))).scalar_one_or_none()
    return found


async def claim_simulation(connection: AsyncConnection, id_: UUID, attempt: UUID) -> bool:
    """Whether it was running: from now on only `attempt` completes it."""
    statement = update(simulations).where(simulations.c.id == id_, _RUNNING).values(attempt=attempt)
    return (await connection.execute(statement)).rowcount == 1


async def complete_simulation(
    connection: AsyncConnection,
    id_: UUID,
    attempt: UUID,
    *,
    method: str,
    skipped: dict[str, int],
    groups: Sequence[GroupResult],
) -> bool:
    """Whether `attempt` could still complete it: not once another one took it over, or it ended."""
    found = {"method": method, "skipped": skipped, "groups": [asdict(group) for group in groups]}
    return await _end(connection, SimulationStatus.COMPLETED, found, simulations.c.id == id_, attempt)


async def fail_simulation(connection: AsyncConnection, id_: UUID, error_code: str) -> bool:
    """Whether it was running: a repeated end changes nothing."""
    return await _end(connection, SimulationStatus.FAILED, {"error_code": error_code}, simulations.c.id == id_)


async def _end(
    connection: AsyncConnection,
    status: SimulationStatus,
    facts: dict[str, Any],
    which: Any,  # noqa: ANN401 - a condition
    attempt: UUID | None = None,
) -> bool:
    statement = update(simulations).where(which, _RUNNING)
    if attempt is not None:
        statement = statement.where(simulations.c.attempt == attempt)
    ended = func.greatest(func.now(), simulations.c.created_at)
    return (await connection.execute(statement.values(status=status.value, finished_at=ended, **facts))).rowcount == 1


def _facts(row: RowMapping) -> dict[str, Any]:
    """The fields of a `SimulationSummary`."""
    scope = row["scope"]
    return {
        **{name: row[name] for name in ("id", "run_id", "error_code", "created_at", "created_by", "finished_at")},
        "scope": Scope(tuple(scope["segments"]), scope["location_code"], scope["item_code"]),
        "changes": tuple(PolicyChange(**change) for change in row["changes"]),
        "status": SimulationStatus(row["status"]),
    }


def _simulation(row: RowMapping) -> Simulation:
    groups = row["groups"]
    return Simulation(
        **_facts(row),
        skipped=row["skipped"],
        groups=None if groups is None else tuple(_group(group) for group in groups),
    )


def _group(told: dict[str, Any]) -> GroupResult:
    return GroupResult(**{**told, "policies": tuple(PolicyResult(**policy) for policy in told["policies"])})
