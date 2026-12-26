"""The `identity.user_preferences` table (migration 20261225_0800_user_locale). A tenant table under forced RLS: a
transaction sees only the tenant it is bound to. Every statement names the user, whom RLS does not know."""

from __future__ import annotations

from typing import cast
from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, Table, Text, Uuid, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.identity.domain.preferences import Locale

user_preferences = Table(
    "user_preferences",
    MetaData(schema="identity"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("user_id", Text, primary_key=True),
    Column("locale", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)


async def read_locale(connection: AsyncConnection, user_id: str) -> Locale | None:
    query = select(user_preferences.c.locale).where(user_preferences.c.user_id == user_id)
    return cast(Locale | None, (await connection.execute(query)).scalar_one_or_none())


async def save_locale(connection: AsyncConnection, tenant_id: UUID, user_id: str, locale: Locale) -> None:
    new = insert(user_preferences).values(tenant_id=tenant_id, user_id=user_id, locale=locale, updated_at=func.now())
    await connection.execute(
        new.on_conflict_do_update(
            index_elements=["tenant_id", "user_id"],
            set_={"locale": new.excluded.locale, "updated_at": new.excluded.updated_at},
        )
    )
