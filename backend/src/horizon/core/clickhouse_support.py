"""The two ClickHouse users of support access (issue #596, ADR-0034, `clickhouse_sql/0016_support.sql`).

- `<database>_support` reads the views of support, and no row of them without a key that PostgreSQL gave out.
- `<database>_support_writer` inserts the hashes of the keys, and reads nothing.

Their passwords are random, unlike those of every other user here: derived ones would need `HORIZON_CH_KEY`, with
which the console could be any tenant's reader. PostgreSQL keeps them in `tenancy.support_logins`, a table that no
runtime role reads, and its functions hand them out (migration 20261231_2000_support_access_numbers). The migration job,
which holds the administrators of both databases, makes them with `ensure_support_users`.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from horizon.core.clickhouse import ClickHouse, Credentials, identifier, provision_service

KEY_SETTING = "SQL_support_key"  # what a read brings its key in: a row policy looks it up
READER, WRITER = "reader", "writer"  # `tenancy.support_logins.purpose`


def support_names(database: str) -> Mapping[str, str]:
    """Each user's name, which is also that of its role and its profile."""
    return {READER: identifier(f"{database}_support"), WRITER: identifier(f"{database}_support_writer")}


async def ensure_support_users(
    clickhouse: ClickHouse, admin: Credentials, engine: AsyncEngine, *, renew: bool = False
) -> None:
    """Make the two users, or bring them to the password that PostgreSQL has, their role and their profile. Safe to
    repeat. With `renew` they get a new password and accept the one before until this runs again without it: a read that
    has just been given the old one still signs in."""
    async with engine.begin() as connection:
        await connection.execute(text("LOCK TABLE tenancy.support_logins IN EXCLUSIVE MODE"))  # one job at a time
        rows = await connection.execute(text("SELECT purpose, password FROM tenancy.support_logins"))
        kept: dict[str, str] = {row.purpose: row.password for row in rows}
        for purpose, name in support_names(clickhouse.database).items():
            before = kept.get(purpose)
            password = secrets.token_urlsafe(32) if renew or before is None else before
            await connection.execute(
                text(
                    "INSERT INTO tenancy.support_logins (purpose, login, password) "
                    "VALUES (:purpose, :login, :password) "
                    "ON CONFLICT (purpose) DO UPDATE SET login = EXCLUDED.login, password = EXCLUDED.password, "
                    "made_at = CASE WHEN support_logins.password = EXCLUDED.password THEN support_logins.made_at "
                    "ELSE now() END"
                ),
                {"purpose": purpose, "login": name, "password": password},
            )
            older = Credentials(name, before) if renew and before is not None else None
            await provision_service(clickhouse, admin, Credentials(name, password), older, f"PROFILE '{name}'")
