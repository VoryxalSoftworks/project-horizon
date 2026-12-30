"""`inventory.policies`: every version of what a tenant set for its item-locations, and its defaults, under its RLS.
Rows are only inserted: the last one of an item-location counts, and one without any value means it has nothing of its
own any more. The defaults are the row without an item."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    Column,
    DateTime,
    Float,
    MetaData,
    Table,
    Text,
    Uuid,
    cast,
    func,
    insert,
    or_,
    select,
    text,
    tuple_,
)
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.selectable import Subquery

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.ids import uuid7
from horizon.modules.inventory.domain.policies import ItemLocation, ItemLocationPolicy, PolicySet, PolicyValues

metadata = MetaData(schema="inventory")
policies = Table(
    "policies",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("save_id", Uuid, nullable=False),
    Column("item_code", Text, nullable=False),  # empty: the tenant's defaults
    Column("location_code", Text, nullable=False),  # empty: the demand has no locations
    Column("lead_time_days", Float),
    Column("lead_time_deviation_days", Float),
    Column("review_days", Float),
    Column("service_level", Float),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
)
_VALUES = ("lead_time_days", "lead_time_deviation_days", "review_days", "service_level")
_DEFAULTS = ItemLocation("")


async def lock_policies(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Let one save of the tenant's policies compare and insert at a time, until this transaction ends."""
    key = f"inventory.policies:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


def _latest(item_code: str | None = None, before: datetime | None = None) -> Subquery:
    query = select(policies).distinct(policies.c.item_code, policies.c.location_code)
    if item_code is not None:
        query = query.where(policies.c.item_code == item_code)
    if before is not None:
        query = query.where(policies.c.recorded_at < before)
    order = (policies.c.item_code, policies.c.location_code, policies.c.recorded_at.desc(), policies.c.id.desc())
    return query.order_by(*order).subquery("latest")


async def read_defaults(connection: AsyncConnection) -> PolicyValues:
    row = (await connection.execute(select(_latest(_DEFAULTS.item_code)))).mappings().one_or_none()
    return PolicyValues() if row is None else _values(row)


async def read_policies(connection: AsyncConnection, before: datetime | None = None) -> PolicySet:
    """All that the tenant has set now, or had just before `before`, by item and location."""
    latest = _latest(before=before)
    query = select(latest).where(_set(latest)).order_by(latest.c.item_code, latest.c.location_code)
    defaults, own = PolicyValues(), []
    for row in (await connection.execute(query)).mappings():
        if row["item_code"] == _DEFAULTS.item_code:
            defaults = _values(row)
        else:
            own.append(_policy(row))
    return PolicySet(defaults, tuple(own))


async def read_some(connection: AsyncConnection, of: Sequence[ItemLocation]) -> dict[ItemLocation, PolicyValues]:
    """What these item-locations have now; one that never had anything is absent."""
    keys = [(one.item_code, one.location_code or "") for one in of]
    table = policies
    query = (
        select(table)
        .distinct(table.c.item_code, table.c.location_code)
        .where(tuple_(table.c.item_code, table.c.location_code).in_(keys))
        .order_by(table.c.item_code, table.c.location_code, table.c.recorded_at.desc(), table.c.id.desc())
    )
    found = [_policy(row) for row in (await connection.execute(query)).mappings()]
    return {policy.of: policy.values for policy in found}


async def read_times(connection: AsyncConnection, locations: Sequence[str]) -> list[tuple[str, str, float, float]]:
    """The item, location, lead time and review period of the item-locations at `locations` that have either now."""
    latest = select(policies).distinct(policies.c.item_code, policies.c.location_code)
    latest = latest.where(policies.c.location_code == func.any(cast(list(locations), ARRAY(Text))))
    order = (policies.c.item_code, policies.c.location_code, policies.c.recorded_at.desc(), policies.c.id.desc())
    last = latest.order_by(*order).subquery("latest")
    query = select(last.c.item_code, last.c.location_code, last.c.lead_time_days, last.c.review_days)
    query = query.where(or_(last.c.lead_time_days.is_not(None), last.c.review_days.is_not(None)))
    return [tuple(row) for row in (await connection.execute(query)).all()]


async def list_policies(
    connection: AsyncConnection, page: PageParams, item_code: str | None
) -> tuple[list[ItemLocationPolicy], str | None]:
    latest = _latest(item_code)
    query = select(latest).where(_set(latest), latest.c.item_code != _DEFAULTS.item_code)
    rows, cursor = await paginate(
        connection,
        query,
        [latest.c.item_code, latest.c.location_code],
        page,
        query_id=query_digest("inventory-policies", item_code or ""),
    )
    return [_policy(row._mapping) for row in rows], cursor


async def insert_policies(
    connection: AsyncConnection, tenant_id: UUID, save_id: UUID, changed: Sequence[ItemLocationPolicy]
) -> None:
    """One save: all its rows have one time, so a run sees all of them or none."""
    now = (await connection.execute(select(func.clock_timestamp()))).scalar_one()  # after the lock
    rows: list[dict[str, Any]] = [
        {
            "tenant_id": tenant_id,
            "id": uuid7(),
            "save_id": save_id,
            "item_code": policy.of.item_code,
            "location_code": policy.of.location_code or "",
            **{name: getattr(policy.values, name) for name in _VALUES},
            "recorded_at": now,
        }
        for policy in changed
    ]
    await connection.execute(insert(policies), rows)


async def insert_defaults(connection: AsyncConnection, tenant_id: UUID, save_id: UUID, values: PolicyValues) -> None:
    await insert_policies(connection, tenant_id, save_id, [ItemLocationPolicy(_DEFAULTS, values)])


def _set(latest: Subquery) -> Any:  # noqa: ANN401 - a SQL condition
    return or_(*(latest.c[name].is_not(None) for name in _VALUES))


def _values(row: RowMapping) -> PolicyValues:
    return PolicyValues(*(row[name] for name in _VALUES))


def _policy(row: RowMapping) -> ItemLocationPolicy:
    return ItemLocationPolicy(ItemLocation(row["item_code"], row["location_code"] or None), _values(row))
