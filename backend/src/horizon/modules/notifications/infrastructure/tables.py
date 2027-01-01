"""The tables of the `notifications` schema (migration 20261225_1200_notifications). Tenant tables under forced RLS: a
transaction sees only the tenant it is bound to. RLS does not know the user, so every statement of a user names them."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    MetaData,
    SmallInteger,
    Table,
    Text,
    Uuid,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.notifications.domain.notices import (
    ALWAYS_TOLD,
    About,
    Channels,
    DeliveryStatus,
    Notice,
    NoticeKind,
)

_metadata = MetaData(schema="notifications")
notices = Table(
    "notices",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("user_id", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("run_id", Uuid),
    Column("plan_version_id", Uuid),
    Column("comment_id", Uuid),
    Column("sop_cycle_id", Uuid),
    Column("sop_stage", Text),
    Column("sop_task_id", Uuid),
    Column("calculation_id", Uuid),
    Column("scope", Text, nullable=False),
    Column("in_app", Boolean, nullable=False),  # false: only its mail was wanted
    Column("created_at", DateTime(timezone=True)),
    Column("read_at", DateTime(timezone=True)),
)
deliveries = Table(
    "deliveries",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("notice_id", Uuid, primary_key=True),
    Column("status", Text, nullable=False),
    Column("attempts", SmallInteger, nullable=False),
    Column("next_attempt_at", DateTime(timezone=True), nullable=False),
    Column("error_code", Text),  # of the last attempt that failed
    Column("finished_at", DateTime(timezone=True)),
)
preferences = Table(
    "preferences",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("user_id", Text, primary_key=True),
    Column("kind", Text, primary_key=True),
    Column("in_app", Boolean, nullable=False),
    Column("mail", Boolean, nullable=False),
    Column("updated_at", DateTime(timezone=True)),
)


def _about(row: Any) -> About:  # noqa: ANN401 - a row of any query that has these columns
    return About(
        run_id=row.run_id,
        plan_version_id=row.plan_version_id,
        comment_id=row.comment_id,
        sop_cycle_id=row.sop_cycle_id,
        sop_stage=row.sop_stage,
        sop_task_id=row.sop_task_id,
        calculation_id=row.calculation_id,
        support=row.kind in ALWAYS_TOLD,
        schedule=row.kind == NoticeKind.SCHEDULE_MISSED,
    )


# ---- notices ---------------------------------------------------------------------------------------------- #


async def add_notice(
    connection: AsyncConnection,
    tenant_id: UUID,
    notice_id: UUID,
    user_id: str,
    kind: NoticeKind,
    about: About,
    scope: str,
    channels: Channels,
) -> None:
    """Write the notice and, when its mail is wanted, the delivery."""
    # The notice first: its trigger makes the tenant due, and a scheduler sees both at the commit.
    await connection.execute(
        insert(notices).values(
            tenant_id=tenant_id,
            id=notice_id,
            user_id=user_id,
            kind=kind.value,
            run_id=about.run_id,
            plan_version_id=about.plan_version_id,
            comment_id=about.comment_id,
            sop_cycle_id=about.sop_cycle_id,
            sop_stage=about.sop_stage,
            sop_task_id=about.sop_task_id,
            calculation_id=about.calculation_id,
            scope=scope,
            in_app=channels.in_app,
        )
    )
    if channels.mail:
        await connection.execute(insert(deliveries).values(tenant_id=tenant_id, notice_id=notice_id))


async def list_notices(
    connection: AsyncConnection, user_id: str, page: PageParams, *, unread: bool
) -> tuple[list[Notice], str | None]:
    query = select(notices).where(notices.c.user_id == user_id, notices.c.in_app)
    if unread:
        query = query.where(notices.c.read_at.is_(None))
    rows, cursor = await paginate(
        connection,
        query,
        [notices.c.id],  # time-ordered (uuid7)
        page,
        query_id=query_digest("notifications", str(unread)),
        descending=True,
    )
    return [
        Notice(row.id, NoticeKind(row.kind), _about(row), row.scope, row.created_at, row.read_at) for row in rows
    ], cursor


async def count_unread(connection: AsyncConnection, user_id: str) -> int:
    query = (
        select(func.count())
        .select_from(notices)
        .where(notices.c.user_id == user_id, notices.c.in_app, notices.c.read_at.is_(None))
    )
    return int((await connection.execute(query)).scalar_one())


async def mark_read(connection: AsyncConnection, user_id: str, notice_id: UUID) -> bool:
    """Whether the user has the notice. One that was read keeps the time it was."""
    result = await connection.execute(
        update(notices)
        .where(notices.c.id == notice_id, notices.c.user_id == user_id, notices.c.in_app)
        .values(read_at=func.coalesce(notices.c.read_at, func.now()))
    )
    return result.rowcount == 1


async def mark_all_read(connection: AsyncConnection, user_id: str) -> None:
    await connection.execute(
        update(notices)
        .where(notices.c.user_id == user_id, notices.c.in_app, notices.c.read_at.is_(None))
        .values(read_at=func.now())
    )


async def delete_older(connection: AsyncConnection, keep: timedelta, batch: int) -> int:
    """Delete at most `batch` notices older than `keep`, with their deliveries. Returns how many."""
    old = select(notices.c.id).where(notices.c.created_at < func.now() - keep).order_by(notices.c.created_at)
    result = await connection.execute(delete(notices).where(notices.c.id.in_(old.limit(batch))))
    return result.rowcount


# ---- preferences ------------------------------------------------------------------------------------------ #


async def read_channels(connection: AsyncConnection, user_id: str) -> dict[NoticeKind, Channels]:
    """The kinds the user chose for; the others have the default."""
    found = await connection.execute(select(preferences).where(preferences.c.user_id == user_id))
    return {NoticeKind(row.kind): Channels(row.in_app, row.mail) for row in found}


async def read_channels_of(
    connection: AsyncConnection, user_ids: Collection[str], kind: NoticeKind
) -> dict[str, Channels]:
    """Where each of these users wants a kind of notice, for those who chose."""
    query = select(preferences).where(preferences.c.user_id.in_(user_ids), preferences.c.kind == kind.value)
    return {row.user_id: Channels(row.in_app, row.mail) for row in await connection.execute(query)}


async def save_channels(
    connection: AsyncConnection, tenant_id: UUID, user_id: str, chosen: Mapping[NoticeKind, Channels]
) -> None:
    rows = [
        {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "kind": kind.value,
            "in_app": channels.in_app,
            "mail": channels.mail,
            "updated_at": func.now(),
        }
        for kind, channels in sorted(chosen.items())
    ]
    new = insert(preferences).values(rows)
    await connection.execute(
        new.on_conflict_do_update(
            index_elements=["tenant_id", "user_id", "kind"],
            set_={name: new.excluded[name] for name in ("in_app", "mail", "updated_at")},
        )
    )


# ---- deliveries ------------------------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Delivery:
    """A delivery and what its mail says."""

    notice_id: UUID
    attempts: int
    user_id: str
    kind: NoticeKind
    about: About
    scope: str
    age: timedelta  # since the notice was made


async def due_deliveries(connection: AsyncConnection, batch: int) -> list[UUID]:
    """The notices whose mail is due, the longest due first."""
    query = (
        select(deliveries.c.notice_id)
        .where(deliveries.c.status == DeliveryStatus.PENDING.value, deliveries.c.next_attempt_at <= func.now())
        .order_by(deliveries.c.next_attempt_at, deliveries.c.notice_id)
        .limit(batch)
    )
    return list((await connection.execute(query)).scalars())


async def lock_due(connection: AsyncConnection, notice_id: UUID) -> Delivery | None:
    """The delivery, locked, when it is due; None when it is not, or not any more."""
    query = (
        select(
            deliveries.c.attempts,
            notices.c.user_id,
            notices.c.kind,
            notices.c.run_id,
            notices.c.plan_version_id,
            notices.c.comment_id,
            notices.c.sop_cycle_id,
            notices.c.sop_stage,
            notices.c.sop_task_id,
            notices.c.calculation_id,
            notices.c.scope,
            (func.now() - notices.c.created_at).label("age"),
        )
        .join(notices, (notices.c.tenant_id == deliveries.c.tenant_id) & (notices.c.id == deliveries.c.notice_id))
        .where(
            deliveries.c.notice_id == notice_id,
            deliveries.c.status == DeliveryStatus.PENDING.value,
            deliveries.c.next_attempt_at <= func.now(),
        )
        .with_for_update(of=deliveries)
    )
    row = (await connection.execute(query)).first()
    if row is None:
        return None
    return Delivery(notice_id, row.attempts, row.user_id, NoticeKind(row.kind), _about(row), row.scope, row.age)


async def count_attempt(connection: AsyncConnection, notice_id: UUID, attempt: int, wait: timedelta) -> None:
    await connection.execute(
        update(deliveries)
        .where(deliveries.c.notice_id == notice_id)
        .values(attempts=attempt, next_attempt_at=func.now() + wait)
    )


async def record_error(connection: AsyncConnection, notice_id: UUID, error_code: str) -> None:
    """Why the last attempt failed; the delivery stays due for the next one."""
    await connection.execute(
        update(deliveries)
        .where(deliveries.c.notice_id == notice_id, deliveries.c.status == DeliveryStatus.PENDING.value)
        .values(error_code=error_code)
    )


async def finish(
    connection: AsyncConnection, notice_id: UUID, status: DeliveryStatus, error_code: str | None = None
) -> None:
    await connection.execute(
        update(deliveries)
        .where(deliveries.c.notice_id == notice_id, deliveries.c.status == DeliveryStatus.PENDING.value)
        .values(status=status.value, error_code=error_code, finished_at=func.now())
    )


async def next_due(connection: AsyncConnection) -> tuple[datetime | None, datetime | None]:
    """When the tenant's next mail is due, and when its oldest notice was made. None where there is none."""
    mail = select(func.min(deliveries.c.next_attempt_at)).where(deliveries.c.status == DeliveryStatus.PENDING.value)
    oldest = select(func.min(notices.c.created_at))
    row = (await connection.execute(select(mail.scalar_subquery(), oldest.scalar_subquery()))).one()
    return row[0], row[1]
