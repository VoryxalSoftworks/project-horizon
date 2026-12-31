"""The table tenancy.support_accesses (migration 20261229_1900_support_access), a tenant table under forced RLS.

Each side writes its own columns only, by the grants of its database role, and a trigger writes every time. A step that
is not allowed any more fails with a check violation."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    ColumnElement,
    DateTime,
    MetaData,
    Row,
    SmallInteger,
    Table,
    Text,
    Uuid,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import INTEGER
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.tenancy.domain.support_access import SupportAccess

accesses = Table(
    "support_accesses",
    MetaData(schema="tenancy"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("requested_by", Text, nullable=False),
    Column("reason", Text, nullable=False),
    Column("hours", SmallInteger, nullable=False),
    Column("requested_at", DateTime(timezone=True), nullable=False),
    Column("answer_by", DateTime(timezone=True), nullable=False),
    Column("answer", Text),
    Column("answered_by", Text),
    Column("answered_at", DateTime(timezone=True)),
    Column("ends_at", DateTime(timezone=True)),
    Column("ended_by_user", Text),
    Column("ended_by_platform", Text),
    Column("lapsed", Boolean, nullable=False),
    Column("ended_at", DateTime(timezone=True)),
    Column("reads", INTEGER, nullable=False),
    Column("list_version", SmallInteger, nullable=False),
)
_USERS = ("answered_by", "ended_by_user")  # columns that `console_rt` may not read


def _columns(*, users: bool) -> list[ColumnElement[Any]]:
    columns: list[ColumnElement[Any]] = [each for each in accesses.c if users or each.name not in _USERS]
    return [*columns, func.clock_timestamp().label("seen_at")]


def _access(row: Row[Any]) -> SupportAccess:
    found = row._mapping
    return SupportAccess(
        id=found["id"],
        requested_by=found["requested_by"],
        reason=found["reason"],
        hours=found["hours"],
        requested_at=found["requested_at"],
        answer_by=found["answer_by"],
        approved=None if found["answer"] is None else found["answer"] == "approved",
        answered_at=found["answered_at"],
        ends_at=found["ends_at"],
        ended_by_platform=found["ended_by_platform"] is not None,
        lapsed=found["lapsed"],
        ended_at=found["ended_at"],
        reads=found["reads"],
        seen_at=found["seen_at"],
        list_version=found["list_version"],
        answered_by=found.get("answered_by"),
        ended_by_user=found.get("ended_by_user"),
    )


async def lock_requests(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Requests for one tenant are made one after another, until the transaction ends."""
    await connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('tenancy.support_access:' || :tenant, 0))"),
        {"tenant": str(tenant_id)},
    )


async def insert_access(
    connection: AsyncConnection, tenant_id: UUID, access_id: UUID, *, requested_by: str, reason: str, hours: int
) -> None:
    await connection.execute(
        insert(accesses).values(
            tenant_id=tenant_id, id=access_id, requested_by=requested_by, reason=reason, hours=hours
        )
    )


async def unfinished_of(connection: AsyncConnection, requested_by: str) -> list[SupportAccess]:
    """What the platform admin asked of the bound tenant and nobody has ended in writing."""
    query = select(*_columns(users=False)).where(accesses.c.requested_by == requested_by, accesses.c.ended_at.is_(None))
    return [_access(row) for row in await connection.execute(query)]


async def find_access(
    connection: AsyncConnection, access_id: UUID, *, users: bool, lock: bool = False
) -> SupportAccess | None:
    query = select(*_columns(users=users)).where(accesses.c.id == access_id)
    if lock:
        query = query.with_for_update()
    row = (await connection.execute(query)).one_or_none()
    return None if row is None else _access(row)


async def page_of_accesses(
    connection: AsyncConnection, page: PageParams, *, users: bool
) -> tuple[list[SupportAccess], str | None]:
    """The bound tenant's accesses, the newest first."""
    rows, cursor = await paginate(
        connection,
        select(*_columns(users=users)),
        [accesses.c.requested_at, accesses.c.id],
        page,
        query_id=query_digest("support-accesses"),
        descending=True,
    )
    return [_access(row) for row in rows], cursor


async def take_step(connection: AsyncConnection, access_id: UUID, **step: object) -> None:
    """Write one step of an access: `answer` with `answered_by` (and, for an approval, `list_version`), `ended_by_user`,
    `ended_by_platform`, `lapsed` or `reads`."""
    await connection.execute(update(accesses).where(accesses.c.id == access_id).values(**step))


async def key_hashes(connection: AsyncConnection, access_id: UUID) -> Sequence[Row[Any]]:
    """The hashes of the keys to ClickHouse that an open access will have: `what` each opens, `key_hash`, and from
    `valid_from` to `valid_until`. Only `worker_rt` may ask (migration 20261231_2000_support_access_numbers)."""
    return (await connection.execute(text("SELECT * FROM support.key_hashes(:access)"), {"access": access_id})).all()


async def writer_login(connection: AsyncConnection) -> tuple[str, str] | None:
    """The name and password of the ClickHouse user that inserts them; None before the migration job made it."""
    row = (await connection.execute(text("SELECT login, password FROM support.writer_login()"))).one_or_none()
    return None if row is None else (row.login, row.password)
