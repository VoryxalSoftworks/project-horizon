"""`inventory.replenishment_calculations`, `inventory.recommendations` and `inventory.purchase_releases` (migration
4e9a7c2d5b81). Every function runs inside a tenant transaction. Decisions, releases and the end of a calculation take
the tenant's lock first, so they happen one after the other."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

import pyarrow as pa
from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    RowMapping,
    Select,
    Table,
    Text,
    Uuid,
    case,
    func,
    insert,
    literal_column,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.inventory.domain.automatic import Inputs
from horizon.modules.inventory.domain.recommendations import (
    Calculation,
    CalculationStatus,
    Recommendation,
    RejectionReason,
    Release,
    State,
)

_metadata = MetaData(schema="inventory")
calculations = Table(
    "replenishment_calculations",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, nullable=False),
    Column("run_id", Uuid, nullable=False),
    Column("edits_seq", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("error_code", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("created_by", Text, nullable=False),
    Column("attempt", Uuid),
    Column("finished_at", DateTime(timezone=True)),
    Column("order_date", Date),
    Column("balance_snapshot_id", Uuid),
    Column("balance_day", Date),
    Column("proposed", Integer),
    Column("skipped", JSONB),
)
recommendations = Table(
    "recommendations",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("calculation_id", Uuid, nullable=False),
    Column("state", Text, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("urgency", Integer, nullable=False),
    Column("item_code", Text, nullable=False),
    Column("location_code", Text, nullable=False),
    Column("order_date", Date, nullable=False),
    Column("lead_time_days", Float, nullable=False),
    Column("review_days", Float, nullable=False),
    Column("expected_receipt", Date, nullable=False),
    Column("quantity", Float, nullable=False),
    Column("suggested_quantity", Float, nullable=False),
    Column("need", Float, nullable=False),
    Column("minimum_order_quantity", Float),
    Column("lot_multiple", Float),
    Column("position", Float, nullable=False),
    Column("reorder_point", Float, nullable=False),
    Column("order_up_to", Float, nullable=False),
    Column("below_reorder_point", Boolean, nullable=False),
    Column("stockout_on", Date),
    Column("reason", Text),
    Column("decided_at", DateTime(timezone=True)),
    Column("decided_by", Text),
    Column("release_id", Uuid),
    Column("released_on", Date),
    Column("counts_until", Date),
    Column("reopened_at", DateTime(timezone=True)),
)
releases = Table(
    "purchase_releases",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("created_by", Text, nullable=False),
    Column("lines", Integer, nullable=False),
)
READ_ROWS = 50_000
KEPT_CALCULATIONS = 2  # whose proposals stay: the newest, and the one that a planner may still have on screen


_RUNNING = calculations.c.status == literal_column("'running'")


async def lock_recommendations(connection: AsyncConnection, tenant_id: UUID) -> datetime:
    """Until this transaction ends, no other decides, releases or ends a calculation of the tenant. Returns the time
    once it is held."""
    key = f"inventory.recommendations:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})
    now: datetime = (await connection.execute(select(func.clock_timestamp()))).scalar_one()
    return now


# ---- calculations ------------------------------------------------------------------------------------------ #


async def insert_calculation(
    connection: AsyncConnection, tenant_id: UUID, id_: UUID, plan_version_id: UUID, run_id: UUID, seq: int, by: str
) -> Calculation:
    values = {"plan_version_id": plan_version_id, "run_id": run_id, "edits_seq": seq, "created_by": by}
    statement = insert(calculations).values(tenant_id=tenant_id, id=id_, **values).returning(*calculations.c)
    return _calculation((await connection.execute(statement)).mappings().one())


async def get_calculation(connection: AsyncConnection, id_: UUID) -> Calculation | None:
    row = (await connection.execute(select(calculations).where(calculations.c.id == id_))).mappings().first()
    return None if row is None else _calculation(row)


async def running_calculation(connection: AsyncConnection) -> UUID | None:
    query = select(calculations.c.id).where(calculations.c.status == literal_column("'running'"))
    return (await connection.execute(query)).scalar_one_or_none()


async def list_calculations(connection: AsyncConnection, page: PageParams) -> tuple[list[Calculation], str | None]:
    """The newest first."""
    rows, cursor = await paginate(
        connection,
        select(calculations),
        [calculations.c.created_at, calculations.c.id],
        page,
        query_id=query_digest("replenishment-calculations"),
        descending=True,
    )
    return [_calculation(row._mapping) for row in rows], cursor


def _newest(count: int = 1) -> Select[Any]:
    """The ids of the last calculations that completed: the proposals of the first are the ones that count."""
    done = calculations.c.status == CalculationStatus.COMPLETED.value
    query = select(calculations.c.id).where(done)
    return query.order_by(calculations.c.created_at.desc(), calculations.c.id.desc()).limit(count)


async def newest_calculation(connection: AsyncConnection) -> UUID | None:
    found: UUID | None = (await connection.execute(_newest())).scalar_one_or_none()
    return found


async def last_inputs(connection: AsyncConnection) -> Inputs | None:
    """What the last calculation that completed was made from."""
    table = calculations.c
    query = select(table.plan_version_id, table.edits_seq, table.balance_snapshot_id, table.balance_day)
    row = (await connection.execute(query.where(table.id.in_(_newest())))).first()
    return None if row is None else Inputs(*row)


async def claim_calculation(connection: AsyncConnection, id_: UUID, attempt: UUID) -> bool:
    """Whether it was running: from now on only `attempt` writes it. Waits for a write of the attempt before."""
    statement = update(calculations).where(calculations.c.id == id_, _RUNNING).values(attempt=attempt)
    return (await connection.execute(statement)).rowcount == 1


async def still_ours(connection: AsyncConnection, id_: UUID, attempt: UUID) -> bool:
    """Whether `attempt` may still write the calculation. Until this transaction ends, no other takes it over or ends
    it."""
    query = select(calculations.c.id).where(calculations.c.id == id_, _RUNNING, calculations.c.attempt == attempt)
    return (await connection.execute(query.with_for_update(read=True))).first() is not None


async def end_calculation(connection: AsyncConnection, id_: UUID, status: CalculationStatus, **facts: object) -> bool:
    """Whether it was running: a repeated end changes nothing."""
    statement = (
        update(calculations)
        .where(calculations.c.id == id_, calculations.c.status == CalculationStatus.RUNNING.value)
        .values(status=status.value, finished_at=func.greatest(func.now(), calculations.c.created_at), **facts)
    )
    return (await connection.execute(statement)).rowcount == 1


async def has_new_urgent(connection: AsyncConnection, calculation_id: UUID) -> bool:
    """Whether the calculation, which has completed, has a proposal below the reorder point for an item-location that
    had none in the one completed before it, whatever was decided on that one. The last statement of a transaction.

    The rows of the calculation were just added, so the database does not know how many there are: without nested loops
    it reads each side once, whatever it guesses."""
    await connection.execute(text("SET LOCAL enable_nestloop = off"))
    statement = text(
        """
        SELECT EXISTS (
            SELECT 1 FROM inventory.recommendations r
            WHERE r.calculation_id = :id AND r.state = 'proposed' AND r.below_reorder_point AND NOT EXISTS (
                SELECT 1 FROM inventory.recommendations p
                WHERE p.calculation_id = :before AND p.below_reorder_point
                    AND p.tenant_id = r.tenant_id AND p.item_code = r.item_code AND p.location_code = r.location_code
            )
        )
        """
    )
    newest = list((await connection.execute(_newest(2))).scalars())
    before = next((one for one in newest if one != calculation_id), None)
    found = await connection.execute(statement, {"id": calculation_id, "before": before})
    return bool(found.scalar_one())


def _calculation(row: RowMapping) -> Calculation:
    values = {name: row[name] for name in Calculation.__dataclass_fields__}
    return Calculation(**{**values, "status": CalculationStatus(row["status"])})


# ---- proposals, by the worker ------------------------------------------------------------------------------ #

_ARRAYS = {
    "id": "uuid",
    "urgency": "integer",
    "item_code": "text",
    "location_code": "text",
    "order_date": "date",
    "lead_time_days": "double precision",
    "review_days": "double precision",
    "expected_receipt": "date",
    "quantity": "double precision",
    "suggested_quantity": "double precision",
    "need": "double precision",
    "minimum_order_quantity": "double precision",
    "lot_multiple": "double precision",
    "position": "double precision",
    "reorder_point": "double precision",
    "order_up_to": "double precision",
    "below_reorder_point": "boolean",
    "stockout_on": "date",
}
_INSERT = text(
    f"INSERT INTO inventory.recommendations (tenant_id, calculation_id, {', '.join(_ARRAYS)}) "  # noqa: S608
    "SELECT CAST(:tenant_id AS uuid), CAST(:calculation_id AS uuid), u.* FROM unnest("
    + ", ".join(f"CAST(:{name} AS {kind}[])" for name, kind in _ARRAYS.items())
    + ") AS u"
)


async def insert_proposals(
    connection: AsyncConnection, tenant_id: UUID, calculation_id: UUID, columns: Mapping[str, list[Any]]
) -> None:
    await connection.execute(_INSERT, {"tenant_id": tenant_id, "calculation_id": calculation_id, **columns})


async def ordered(connection: AsyncConnection, balance_day: date) -> pa.Table:
    """What was accepted and is not in the balances of `balance_day`, by item-location: `shown` where they say what is
    on order, `unshown` where they do not; and the day of the last one accepted. All of the tenant's at once: old
    releases are left out by an index, so it does not grow with the history."""
    batches = []
    async for part in (await connection.stream(_ORDERED, {"day": balance_day})).partitions(READ_ROWS):
        columns = zip(*part, strict=True)
        arrays = [pa.array(list(values), field.type) for values, field in zip(columns, _ORDERED_SCHEMA, strict=True)]
        batches.append(pa.RecordBatch.from_arrays(arrays, schema=_ORDERED_SCHEMA))
    return pa.Table.from_batches(batches, schema=_ORDERED_SCHEMA)


# A balance is of the start of its day, so what was released on that day or later is not in it.
_ORDERED = text(
    """
    SELECT item_code, location_code,
        coalesce(sum(quantity) FILTER (WHERE state = 'accepted' OR released_on >= :day), 0) AS shown,
        coalesce(sum(quantity) FILTER (
            WHERE state = 'accepted' OR released_on + CAST(ceil(lead_time_days) AS integer) > :day), 0) AS unshown,
        max((decided_at AT TIME ZONE 'UTC')::date) AS last_accepted
    FROM inventory.recommendations
    WHERE state = 'accepted' OR (state = 'exported' AND counts_until >= :day)
    GROUP BY item_code, location_code
    """
)
_ORDERED_FIELDS: list[pa.Field[pa.DataType]] = [
    pa.field("item_code", pa.string()),
    pa.field("location_code", pa.string()),
    pa.field("shown", pa.float64()),
    pa.field("unshown", pa.float64()),
    pa.field("last_accepted", pa.date32()),
]
_ORDERED_SCHEMA = pa.schema(_ORDERED_FIELDS)


async def drop_accepted_meanwhile(connection: AsyncConnection, calculation_id: UUID, since: datetime) -> int:
    """Take back the proposals of item-locations with one accepted since `since`: the calculation did not count it."""
    statement = text(
        """
        DELETE FROM inventory.recommendations r USING inventory.recommendations o
        WHERE o.state IN ('accepted', 'exported') AND o.decided_at >= :since
            AND r.tenant_id = o.tenant_id AND r.item_code = o.item_code AND r.location_code = o.location_code
            AND r.state = 'proposed' AND r.calculation_id = :calculation
        """
    )
    return (await connection.execute(statement, {"since": since, "calculation": calculation_id})).rowcount


async def delete_proposals_of(connection: AsyncConnection, calculation_id: UUID, limit: int) -> int:
    """Up to `limit` of a calculation that starts again."""
    return await _delete(connection, [calculation_id], limit)


async def delete_old_proposals(connection: AsyncConnection, limit: int) -> int:
    """Up to `limit` proposals of the calculations before the last `KEPT_CALCULATIONS` that completed."""
    kept = select(calculations.c.created_at).where(calculations.c.id.in_(_newest(KEPT_CALCULATIONS)))
    first = kept.order_by(calculations.c.created_at).limit(1).scalar_subquery()
    old = select(calculations.c.id).where(calculations.c.created_at < first, calculations.c.status != "running")
    return await _delete(connection, list((await connection.execute(old)).scalars()), limit)


async def _plan_with_the_ids(connection: AsyncConnection) -> None:
    """For a statement with thousands of ids, until this transaction ends. After five of a kind the database keeps one
    plan for any ids, which compares each row with every one of them: seconds for 10,000 instead of 0.1 s."""
    await connection.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))


async def _delete(connection: AsyncConnection, of: Sequence[UUID], limit: int) -> int:
    """In two statements: as one, the database may plan a join before it has counted the rows just added, and take
    minutes."""
    found = text(
        "SELECT id FROM inventory.recommendations WHERE state = 'proposed' "
        "AND calculation_id = ANY(CAST(:of AS uuid[])) LIMIT :limit"
    )
    ids = list((await connection.execute(found, {"of": list(of), "limit": limit})).scalars())
    await _plan_with_the_ids(connection)
    statement = text(
        "DELETE FROM inventory.recommendations WHERE state = 'proposed' AND id = ANY(CAST(:ids AS uuid[]))"
    )
    return (await connection.execute(statement, {"ids": ids})).rowcount


async def reopened_since(connection: AsyncConnection, since: datetime) -> bool:
    """Whether an acceptance was taken back since `since`: the calculation counted it as ordered."""
    query = select(recommendations.c.id).where(recommendations.c.reopened_at >= since).limit(1)
    return (await connection.execute(query)).first() is not None


# ---- decisions, by the API --------------------------------------------------------------------------------- #


async def read_some(connection: AsyncConnection, ids: Sequence[UUID]) -> dict[UUID, Recommendation]:
    newest = await newest_calculation(connection)
    query = select(recommendations).where(recommendations.c.id.in_(ids))
    found = [_recommendation(row, newest) for row in (await connection.execute(query)).mappings()]
    return {one.id: one for one in found}


async def change(connection: AsyncConnection, ids: Sequence[UUID], **values: object) -> None:
    """Under the lock, with these read after it."""
    revision = recommendations.c.revision + 1
    statement = update(recommendations).where(recommendations.c.id.in_(ids)).values(revision=revision, **values)
    await connection.execute(statement)


async def reopen(connection: AsyncConnection, ids: Sequence[UUID], now: datetime) -> None:
    """As `change`, for accepted and rejected ones."""
    accepted = recommendations.c.state == State.ACCEPTED.value
    since = case((accepted, now), else_=recommendations.c.reopened_at)
    nothing = {"reason": None, "decided_at": None, "decided_by": None}
    await change(connection, ids, state=State.PROPOSED.value, reopened_at=since, **nothing)


async def list_recommendations(
    connection: AsyncConnection, page: PageParams, state: State, item_code: str | None, location_code: str | None
) -> tuple[list[Recommendation], str | None]:
    """The most urgent first: below the reorder point, then by the days of stock left."""
    table, newest = recommendations.c, await newest_calculation(connection)
    stored = State.PROPOSED if state is State.EXPIRED else state
    # Written out, since a partial index is only used for a condition that the planner can read.
    query = select(recommendations).where(table.state == literal_column(f"'{stored.value}'"))
    if state is State.PROPOSED:
        query = query.where(table.calculation_id == newest)
    elif state is State.EXPIRED:
        old = calculations.c.status == CalculationStatus.COMPLETED.value
        query = query.where(table.calculation_id.in_(select(calculations.c.id).where(old, calculations.c.id != newest)))
    if item_code is not None:
        query = query.where(table.item_code == item_code)
    if location_code is not None:
        query = query.where(table.location_code == location_code)
    rows, cursor = await paginate(
        connection,
        query,
        [table.urgency, table.item_code, table.location_code, table.id],
        page,
        query_id=query_digest("recommendations", state.value, str(newest), item_code or "", location_code or ""),
    )
    return [_recommendation(row._mapping, newest) for row in rows], cursor


def _recommendation(row: RowMapping, newest: UUID | None) -> Recommendation:
    state = State(row["state"])
    if state is State.PROPOSED and row["calculation_id"] != newest:
        state = State.EXPIRED
    values = {name: row[name] for name in Recommendation.__dataclass_fields__}
    reason = None if row["reason"] is None else RejectionReason(row["reason"])
    return Recommendation(**{**values, "state": state, "reason": reason})


# ---- releases ---------------------------------------------------------------------------------------------- #


async def accepted_ids(connection: AsyncConnection, limit: int) -> tuple[list[UUID], int]:
    """Up to `limit` accepted suggestions, the most urgent first, and how many there are in all."""
    table = recommendations.c
    accepted = table.state == literal_column("'accepted'")
    order = (table.urgency, table.item_code, table.location_code, table.id)
    found = (await connection.execute(select(table.id).where(accepted).order_by(*order).limit(limit))).scalars().all()
    total: int = (
        await connection.execute(select(func.count()).select_from(recommendations).where(accepted))
    ).scalar_one()
    return list(found), total


async def insert_release(connection: AsyncConnection, tenant_id: UUID, id_: UUID, by: str, lines: int) -> Release:
    statement = insert(releases).values(tenant_id=tenant_id, id=id_, created_by=by, lines=lines)
    return _release((await connection.execute(statement.returning(*releases.c))).mappings().one())


async def release(connection: AsyncConnection, release_id: UUID, ids: Sequence[UUID], day: date) -> int:
    """Under the lock. One array and not a parameter each: a release may have 50,000."""
    await _plan_with_the_ids(connection)
    statement = text(
        "UPDATE inventory.recommendations SET state = 'exported', revision = revision + 1, release_id = :release, "
        "released_on = :day, counts_until = CAST(:day AS date) "
        "+ CAST(ceil(greatest(lead_time_days, review_days)) AS integer) "
        "WHERE id = ANY(CAST(:ids AS uuid[])) AND state = 'accepted'"
    )
    return (await connection.execute(statement, {"release": release_id, "day": day, "ids": list(ids)})).rowcount


async def get_release(connection: AsyncConnection, id_: UUID) -> Release | None:
    row = (await connection.execute(select(releases).where(releases.c.id == id_))).mappings().first()
    return None if row is None else _release(row)


async def list_releases(connection: AsyncConnection, page: PageParams) -> tuple[list[Release], str | None]:
    """The newest first."""
    rows, cursor = await paginate(
        connection,
        select(releases),
        [releases.c.created_at, releases.c.id],
        page,
        query_id=query_digest("purchase-releases"),
        descending=True,
    )
    return [_release(row._mapping) for row in rows], cursor


async def list_lines(
    connection: AsyncConnection, release_id: UUID, page: PageParams
) -> tuple[list[Recommendation], str | None]:
    """By item and location."""
    table = recommendations.c
    rows, cursor = await paginate(
        connection,
        select(recommendations).where(table.release_id == release_id),
        [table.item_code, table.location_code, table.id],
        page,
        query_id=query_digest("purchase-release-lines", str(release_id)),
    )
    return [_recommendation(row._mapping, None) for row in rows], cursor


@dataclass(frozen=True, slots=True)
class After:
    item_code: str
    location_code: str
    id: UUID


async def read_lines(
    connection: AsyncConnection, release_id: UUID, names: Sequence[str], after: After | None, limit: int
) -> list[RowMapping]:
    table = recommendations.c
    query = select(*(table[name] for name in names)).where(table.release_id == release_id)
    if after is not None:
        key = (after.item_code, after.location_code, after.id)
        query = query.where(tuple_(table.item_code, table.location_code, table.id) > tuple_(*key))
    query = query.order_by(table.item_code, table.location_code, table.id).limit(limit)
    return list((await connection.execute(query)).mappings())


def _release(row: RowMapping) -> Release:
    return Release(row["id"], row["created_at"], row["created_by"], row["lines"])


async def clock(connection: AsyncConnection) -> datetime:
    now: datetime = (await connection.execute(select(func.clock_timestamp()))).scalar_one()
    return now
