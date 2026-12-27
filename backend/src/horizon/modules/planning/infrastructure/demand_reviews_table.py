"""`planning.demand_reviews`, `planning.demand_review_owners` and `planning.demand_review_sign_offs` (migration
8d3f5b1c7e64). Every function runs inside a tenant transaction; those that write, under the plan version's lock."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import Column, DateTime, Integer, MetaData, Table, Text, Uuid, and_, func, insert, select
from sqlalchemy import update as update_
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.planning.domain.demand_review import DemandReview, Owner

_metadata = MetaData(schema="planning")
reviews = Table(
    "demand_reviews",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, primary_key=True),
    Column("due_at", DateTime(timezone=True), nullable=False),
    Column("round", Integer, nullable=False),
    Column("set_by", Text, nullable=False),
    Column("set_at", DateTime(timezone=True)),
)
owners = Table(
    "demand_review_owners",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, primary_key=True),
    Column("round", Integer, primary_key=True),
    Column("user_id", Text, primary_key=True),
)
sign_offs = Table(
    "demand_review_sign_offs",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, primary_key=True),
    Column("round", Integer, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("user_id", Text, primary_key=True),
    Column("signed_at", DateTime(timezone=True)),
)


async def get_review(connection: AsyncConnection, plan_version_id: UUID, seq: int) -> DemandReview | None:
    """The review with the owners of its round, and the sign-offs of `seq`, the newest event of the version's log."""
    query = (
        select(reviews, owners.c.user_id, sign_offs.c.signed_at)
        .join(
            owners,
            and_(
                owners.c.tenant_id == reviews.c.tenant_id,
                owners.c.plan_version_id == reviews.c.plan_version_id,
                owners.c.round == reviews.c.round,
            ),
        )
        .outerjoin(
            sign_offs,
            and_(
                sign_offs.c.tenant_id == owners.c.tenant_id,
                sign_offs.c.plan_version_id == owners.c.plan_version_id,
                sign_offs.c.round == owners.c.round,
                sign_offs.c.seq == seq,
                sign_offs.c.user_id == owners.c.user_id,
            ),
        )
        .where(reviews.c.plan_version_id == plan_version_id)
        .order_by(owners.c.user_id)
    )
    rows = (await connection.execute(query)).all()
    if not rows:
        return None
    one = rows[0]
    signed = tuple(Owner(row.user_id, row.signed_at) for row in rows)
    return DemandReview(plan_version_id, one.due_at, one.round, one.set_by, one.set_at, seq, signed)


async def add_review(
    connection: AsyncConnection,
    tenant_id: UUID,
    plan_version_id: UUID,
    due_at: datetime,
    user_ids: Sequence[str],
    by: str,
) -> None:
    values = {"tenant_id": tenant_id, "plan_version_id": plan_version_id, "due_at": due_at, "round": 1, "set_by": by}
    await connection.execute(insert(reviews).values(**values))
    await _add_owners(connection, tenant_id, plan_version_id, 1, user_ids)


async def change_review(
    connection: AsyncConnection,
    tenant_id: UUID,
    review: DemandReview,
    due_at: datetime,
    user_ids: Sequence[str],
    by: str,
) -> None:
    """Another deadline, and with other owners another round."""
    values: dict[str, object] = {"due_at": due_at, "set_by": by, "set_at": func.now()}
    others = set(user_ids) != {owner.user_id for owner in review.owners}
    if others:
        values["round"] = review.round + 1
    await _update(connection, review.plan_version_id, values)
    if others:
        await _add_owners(connection, tenant_id, review.plan_version_id, review.round + 1, user_ids)


async def start_round(connection: AsyncConnection, tenant_id: UUID, review: DemandReview) -> None:
    """The same owners sign again."""
    await _update(connection, review.plan_version_id, {"round": review.round + 1})
    user_ids = [owner.user_id for owner in review.owners]
    await _add_owners(connection, tenant_id, review.plan_version_id, review.round + 1, user_ids)


async def add_sign_off(connection: AsyncConnection, tenant_id: UUID, review: DemandReview, user_id: str) -> None:
    values = {"tenant_id": tenant_id, "plan_version_id": review.plan_version_id, "round": review.round}
    await connection.execute(insert(sign_offs).values(**values, seq=review.seq, user_id=user_id))


async def _update(connection: AsyncConnection, plan_version_id: UUID, values: dict[str, object]) -> None:
    await connection.execute(update_(reviews).where(reviews.c.plan_version_id == plan_version_id).values(**values))


async def _add_owners(
    connection: AsyncConnection, tenant_id: UUID, plan_version_id: UUID, round_: int, user_ids: Sequence[str]
) -> None:
    of = {"tenant_id": tenant_id, "plan_version_id": plan_version_id, "round": round_}
    await connection.execute(insert(owners), [{**of, "user_id": user_id} for user_id in user_ids])
