"""`tenancy.tenant_requests` (migration 20261229_1800_tenant_requests). It is no tenant's table, so no tenant is bound:
its policies give `console_rt` and `provision_rt` what each may do, and every other role nothing. All times are the
database's."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    MetaData,
    Row,
    Select,
    SmallInteger,
    Table,
    Text,
    Uuid,
    and_,
    exists,
    func,
    insert,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.tenancy.domain.tenant_requests import (
    A_DAY_AT_MOST,
    KEPT,
    LATE,
    LEASE,
    LOOK_AGAIN,
    MADE_NOTHING,
    Backlog,
    Reason,
    RequestState,
    TenantRequest,
    wait_after,
)
from horizon.modules.tenancy.infrastructure.tenants_table import tenants

requests = Table(
    "tenant_requests",
    MetaData(schema="tenancy"),
    Column("id", Uuid, primary_key=True),
    Column("slug", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("requested_by", Text, nullable=False),
    Column("requested_at", DateTime(timezone=True), nullable=False),
    Column("state", Text, nullable=False),
    Column("reason", Text),
    Column("attempts", SmallInteger, nullable=False),
    Column("next_attempt_at", DateTime(timezone=True), nullable=False),
    Column("leased_until", DateTime(timezone=True)),
    Column("ended_at", DateTime(timezone=True)),
    Column("made_tenant", Boolean, nullable=False),
)
_FORGOTTEN_AT_ONCE = 100


def _request(row: Row[Any]) -> TenantRequest:
    found = row._mapping
    return TenantRequest(
        id=found["id"],
        slug=found["slug"],
        name=found["name"],
        requested_by=found["requested_by"],
        requested_at=found["requested_at"],
        state=cast(RequestState, found["state"]),
        reason=None if found["reason"] is None else Reason(found["reason"]),
        attempts=found["attempts"],
        next_attempt_at=found["next_attempt_at"],
        ended_at=found["ended_at"],
        late=found.get("late", False),
        tenant_id=found.get("tenant_id"),
        repeated_by=found.get("repeated_by"),
    )


# ---- the console ------------------------------------------------------------------------------------------- #


async def lock_requests(connection: AsyncConnection) -> None:
    """One request is recorded at a time, so what was checked still holds when the row is written."""
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('tenancy.tenant_requests'))"))


async def insert_request(
    connection: AsyncConnection, request_id: UUID, slug: str, name: str, requested_by: str
) -> TenantRequest:
    statement = insert(requests).values(id=request_id, slug=slug, name=name, requested_by=requested_by)
    return _request((await connection.execute(statement.returning(*requests.c))).one())


async def last_of_slug(connection: AsyncConnection, slug: str) -> TenantRequest | None:
    found = await connection.execute(
        select(requests).where(requests.c.slug == slug).order_by(requests.c.id.desc()).limit(1)
    )
    row = found.one_or_none()
    return None if row is None else _request(row)


async def count_open(connection: AsyncConnection) -> int:
    found = await connection.execute(select(func.count()).select_from(requests).where(requests.c.ended_at.is_(None)))
    return int(found.scalar_one())


def _shown() -> Select[Any]:
    """The requests as the console shows them: whether nobody takes one that is due, the tenant that came of it, and the
    last request for the same one. Only `console_rt` sees every tenant (`console_directory`)."""
    other = requests.alias("other")
    same = and_(other.c.slug == requests.c.slug, other.c.name == requests.c.name)
    last = select(other.c.id).where(same, other.c.id > requests.c.id).order_by(other.c.id.desc()).limit(1)
    made = and_(
        tenants.c.slug == requests.c.slug, tenants.c.name == requests.c.name, exists().where(same, other.c.made_tenant)
    )
    due = func.coalesce(requests.c.leased_until, requests.c.next_attempt_at)
    return select(
        *requests.c,
        and_(requests.c.ended_at.is_(None), due < func.now() - LATE).label("late"),
        tenants.c.id.label("tenant_id"),
        last.scalar_subquery().label("repeated_by"),
    ).select_from(requests.outerjoin(tenants, made))


async def select_request(connection: AsyncConnection, request_id: UUID) -> TenantRequest | None:
    row = (await connection.execute(_shown().where(requests.c.id == request_id))).one_or_none()
    return None if row is None else _request(row)


async def select_requests(connection: AsyncConnection, page: PageParams) -> tuple[list[TenantRequest], str | None]:
    """One page of all requests, the newest first: ids are UUIDv7."""
    query_id = query_digest("tenant_requests")
    rows, cursor = await paginate(connection, _shown(), [requests.c.id], page, query_id=query_id, descending=True)
    return [_request(row) for row in rows], cursor


# ---- the provisioner --------------------------------------------------------------------------------------- #

_COLUMNS = "id, slug, name, requested_by, requested_at, state, reason, attempts, next_attempt_at, ended_at"


async def _day_is_full(connection: AsyncConnection) -> bool:
    """Whether `A_DAY_AT_MOST` requests were begun in 24 hours, without those that ended before anything was made."""
    begun = await connection.execute(
        text(
            "SELECT count(*) FROM tenancy.tenant_requests WHERE first_attempt_at > now() - interval '24 hours' "
            "AND NOT (state = 'failed' AND NOT made_tenant AND reason = ANY(:nothing))"
        ),
        {"nothing": sorted(MADE_NOTHING)},
    )
    return bool(begun.scalar_one() >= A_DAY_AT_MOST)


async def _put_off_the_rest(connection: AsyncConnection) -> None:
    """Those that were not begun wait, and say why."""
    await connection.execute(
        text(
            "UPDATE tenancy.tenant_requests SET reason = :reason, next_attempt_at = now() + CAST(:later AS interval) "
            "WHERE ended_at IS NULL AND first_attempt_at IS NULL AND next_attempt_at <= now()"
        ),
        {"reason": Reason.DAILY_LIMIT.value, "later": LOOK_AGAIN},
    )


async def take_request(connection: AsyncConnection) -> TenantRequest | None:
    """Lease the request that is due the longest: one that waits, or one whose lease ended, since who had it stopped.
    None when there is none. Once the day is full no other is begun, and one that was begun goes on."""
    # One at a time, so two provisioners do not both begin the last one of the day.
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('tenancy.tenant_requests.take'))"))
    is_full = await _day_is_full(connection)
    if is_full:
        await _put_off_the_rest(connection)
    found = await connection.execute(
        text(
            "UPDATE tenancy.tenant_requests SET state = 'creating', reason = NULL, attempts = attempts + 1, "  # noqa: S608 - a constant
            "first_attempt_at = coalesce(first_attempt_at, now()), leased_until = now() + CAST(:lease AS interval) "
            "WHERE id = (SELECT id FROM tenancy.tenant_requests WHERE ended_at IS NULL "
            "AND coalesce(leased_until, next_attempt_at) <= now() AND (first_attempt_at IS NOT NULL OR NOT :is_full) "
            f"ORDER BY next_attempt_at, id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING {_COLUMNS}"
        ),
        {"lease": LEASE, "is_full": is_full},
    )
    row = found.one_or_none()
    return None if row is None else _request(row)


async def mark_made(connection: AsyncConnection, request_id: UUID) -> None:
    """The request made its tenant: in the transaction that makes it."""
    await connection.execute(
        text("UPDATE tenancy.tenant_requests SET made_tenant = true WHERE id = :id"), {"id": request_id}
    )


async def was_made(connection: AsyncConnection, slug: str, name: str) -> bool:
    """Whether a request made the tenant of this slug and name, and not the operator's command, or somebody before."""
    found = await connection.execute(
        select(exists().where(requests.c.slug == slug, requests.c.name == name, requests.c.made_tenant))
    )
    return bool(found.scalar_one())


async def settle_request(connection: AsyncConnection, request: TenantRequest, reason: Reason | None) -> RequestState:
    """Say how the attempt went: done without a `reason`; else it waits for the next, or failed. The state it is in now.
    Raises `LeaseLost` when another attempt has begun since: that one says it."""
    wait = None if reason is None else wait_after(reason, request.attempts)
    state: RequestState = "waiting"
    if reason is None:
        state = "done"
    elif wait is None:
        state = "failed"
    found = await connection.execute(
        text(
            "UPDATE tenancy.tenant_requests SET state = :state, reason = :reason, leased_until = NULL, "
            "next_attempt_at = now() + CAST(:wait AS interval), "
            "ended_at = CASE WHEN :ended THEN now() END "
            "WHERE id = :id AND state = 'creating' AND attempts = :attempts"
        ),
        {
            "state": state,
            "reason": None if reason is None else reason.value,
            "wait": wait or timedelta(0),
            "ended": state != "waiting",
            "id": request.id,
            "attempts": request.attempts,
        },
    )
    if found.rowcount != 1:
        raise LeaseLost
    return state


class LeaseLost(Exception):
    """The request was taken again meanwhile."""


async def forget_requests(connection: AsyncConnection) -> int:
    """Delete requests that ended `KEPT` ago, some at a time."""
    found = await connection.execute(
        text(
            "DELETE FROM tenancy.tenant_requests WHERE id IN (SELECT id FROM tenancy.tenant_requests "
            "WHERE ended_at < now() - CAST(:kept AS interval) ORDER BY ended_at LIMIT :most)"
        ),
        {"kept": KEPT, "most": _FORGOTTEN_AT_ONCE},
    )
    return found.rowcount


async def select_backlog(connection: AsyncConnection) -> Backlog:
    """How long the open requests wait: `OPEN_AT_MOST` rows."""
    found = await connection.execute(
        text(
            "SELECT coalesce(extract(epoch FROM now() - min(coalesce(leased_until, next_attempt_at)) "
            "FILTER (WHERE coalesce(leased_until, next_attempt_at) <= now())), 0) AS lag, "
            "coalesce(extract(epoch FROM now() - min(requested_at)), 0) AS waiting "
            "FROM tenancy.tenant_requests WHERE ended_at IS NULL"
        )
    )
    row = found.one()
    return Backlog(lag=float(row.lag), waiting=float(row.waiting))
