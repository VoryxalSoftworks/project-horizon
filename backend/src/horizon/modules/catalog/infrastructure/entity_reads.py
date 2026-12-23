"""Reads of single entities and pages of them, now or as of a time. Every function runs inside a tenant transaction."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Row, Select, Table, func, select, true
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.catalog.domain.entities import EntityRecord, EntityVersion
from horizon.modules.catalog.infrastructure.master_tables import ENTITY_TABLES, HISTORY_TABLES


def _current(dataset: str) -> tuple[Select[Any], Table]:
    """The entities as they are now. `valid_from` is that of the latest version."""
    table, _ = ENTITY_TABLES[dataset]
    history = HISTORY_TABLES[dataset]
    since = (
        select(func.max(history.c.valid_from))
        .where(history.c.tenant_id == table.c.tenant_id, history.c.entity_id == table.c.id)
        .scalar_subquery()
    )
    columns = [table.c[name] for name in CONTRACTS[dataset].names]
    return select(
        table.c.id,
        *columns,
        table.c.active,
        table.c.placeholder,
        func.coalesce(since, table.c.updated_at).label("valid_from"),
    ), table


def _as_of(dataset: str, moment: datetime) -> tuple[Select[Any], Any]:
    """The entities as they were at `moment`: for each, its last version by then, one probe of the history's key."""
    table, code = ENTITY_TABLES[dataset]
    history = HISTORY_TABLES[dataset]
    version = (
        select(history)
        .where(
            history.c.tenant_id == table.c.tenant_id,
            history.c.entity_id == table.c.id,
            history.c.valid_from <= moment,
        )
        .order_by(history.c.valid_from.desc())
        .limit(1)
        .lateral("version")
    )
    columns = [version.c[name] for name in CONTRACTS[dataset].names if name != code]
    query = select(
        table.c.id, table.c[code], *columns, version.c.active, version.c.placeholder, version.c.valid_from
    ).select_from(table.join(version, true()))
    return query, version


def _record(dataset: str, row: Row[Any], entity_id: UUID) -> EntityRecord:
    values = row._mapping
    return EntityRecord(
        id=entity_id,
        values={name: values[name] for name in CONTRACTS[dataset].names},
        active=values["active"],
        placeholder=values["placeholder"],
        valid_from=values["valid_from"],
    )


async def read_entity(
    connection: AsyncConnection, dataset: str, entity_id: UUID, *, as_of: datetime | None = None
) -> EntityRecord | None:
    table, _ = ENTITY_TABLES[dataset]
    query, _source = _current(dataset) if as_of is None else _as_of(dataset, as_of)
    row = (await connection.execute(query.where(table.c.id == entity_id))).one_or_none()
    return None if row is None else _record(dataset, row, entity_id)


async def lock_entity(connection: AsyncConnection, dataset: str, entity_id: UUID) -> None:
    """Hold the entity's row until this transaction ends, so what is read next is what a change replaces."""
    table, _ = ENTITY_TABLES[dataset]
    await connection.execute(select(table.c.id).where(table.c.id == entity_id).with_for_update())


async def read_entity_page(
    connection: AsyncConnection,
    dataset: str,
    page: PageParams,
    *,
    code: str | None,
    active: bool | None,
    as_of: datetime | None,
) -> tuple[list[EntityRecord], str | None]:
    """One page of the dataset's entities, by code."""
    table, key = ENTITY_TABLES[dataset]
    query, source = _current(dataset) if as_of is None else _as_of(dataset, as_of)
    if code is not None:
        query = query.where(table.c[key] == code)
    if active is not None:
        query = query.where(source.c.active.is_(active))
    moment = "" if as_of is None else as_of.isoformat()
    query_id = query_digest(f"catalog.{dataset}", code or "", str(active), moment)
    rows, cursor = await paginate(connection, query, [table.c[key]], page, query_id=query_id)
    return [_record(dataset, row, row._mapping["id"]) for row in rows], cursor


async def read_entity_versions(
    connection: AsyncConnection, dataset: str, entity_id: UUID, page: PageParams
) -> tuple[list[EntityVersion], str | None]:
    """One page of the entity's versions, the newest first."""
    history = HISTORY_TABLES[dataset]
    versions = (
        select(history, func.lead(history.c.valid_from).over(order_by=history.c.valid_from).label("valid_to"))
        .where(history.c.entity_id == entity_id)
        .subquery("versions")
    )
    rows, cursor = await paginate(
        connection,
        select(versions),
        [versions.c.valid_from],
        page,
        query_id=query_digest(f"catalog.{dataset}.versions", str(entity_id)),
        descending=True,
    )
    return [
        EntityVersion(_record(dataset, row, entity_id), row._mapping["valid_to"], row._mapping["batch_id"])
        for row in rows
    ], cursor
