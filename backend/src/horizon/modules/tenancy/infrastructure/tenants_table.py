"""The tenancy.tenants table (migration 20261211_0420_tenants). Forced RLS keyed on `id`: a transaction
sees only the row of the tenant it is bound to."""

from __future__ import annotations

from typing import cast
from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, Row, Table, Text, Uuid, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.tenancy.domain.errors import TenantSlugTaken
from horizon.modules.tenancy.domain.tenant import Tenant, TenantStatus

UNIQUE_VIOLATION = "23505"

tenants = Table(
    "tenants",
    MetaData(schema="tenancy"),
    Column("id", Uuid, primary_key=True),
    Column("slug", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)


def _tenant(row: Row[tuple[UUID, str, str, str, object]]) -> Tenant:
    mapping = row._mapping
    return Tenant(
        id=mapping["id"],
        slug=mapping["slug"],
        name=mapping["name"],
        status=cast(TenantStatus, mapping["status"]),
        created_at=mapping["created_at"],
    )


async def insert_tenant(connection: AsyncConnection, tenant_id: UUID, slug: str, name: str) -> Tenant:
    """Insert one tenant. The transaction must be bound to `tenant_id`, or the policy refuses the row."""
    statement = insert(tenants).values(id=tenant_id, slug=slug, name=name).returning(*tenants.c)
    try:
        row = (await connection.execute(statement)).one()
    except IntegrityError as error:
        if getattr(error.orig, "sqlstate", None) == UNIQUE_VIOLATION:  # the slug: ids are UUIDv7
            raise TenantSlugTaken("another tenant has this slug") from None
        raise
    return _tenant(row)


async def select_tenant(connection: AsyncConnection, tenant_id: UUID) -> Tenant | None:
    """The bound tenant's row. The id filter repeats the policy, so the query is right on its own as well."""
    row = (await connection.execute(select(tenants).where(tenants.c.id == tenant_id))).one_or_none()
    return None if row is None else _tenant(row)


async def select_by_slug(connection: AsyncConnection, slug: str) -> Tenant | None:
    """The tenant with this slug. As `select_directory`, only `console_rt` sees one that is not bound."""
    row = (await connection.execute(select(tenants).where(tenants.c.slug == slug))).one_or_none()
    return None if row is None else _tenant(row)


async def select_directory(
    connection: AsyncConnection, prefix: str, page: PageParams
) -> tuple[list[Tenant], str | None]:
    """One page of all tenants whose slug starts with `prefix`, by slug. Only `console_rt` sees more than the bound
    tenant (the policy `console_directory`); any other role gets that tenant's row, or none."""
    query = select(tenants)
    if prefix:
        query = query.where(tenants.c.slug.startswith(prefix, autoescape=True))
    rows, cursor = await paginate(connection, query, [tenants.c.slug], page, query_id=query_digest("tenants", prefix))
    return [_tenant(row) for row in rows], cursor
