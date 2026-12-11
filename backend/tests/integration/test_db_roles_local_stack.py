"""The roles on the local stack's `horizon` database after `make up` (08-multi-tenancy-and-security §4.3)."""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from horizon.core.db_roles import ADMIN, API, OWNER, RUNTIME_ROLES, bootstrap_database, local_passwords
from horizon.core.settings import load_settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database_roles")]


async def _attributes() -> dict[str, tuple[bool, bool, bool, bool]]:
    settings = load_settings(local_database_role=ADMIN)
    assert settings.pg_password is not None
    connection = await asyncpg.connect(
        host=settings.pg_host,
        port=settings.pg_port,
        user=settings.pg_user,
        password=settings.pg_password.get_secret_value(),
        database=settings.pg_database,
    )
    try:
        rows = await connection.fetch(
            """SELECT rolname, rolsuper, rolbypassrls, rolinherit,
                      pg_has_role(rolname, $1, 'MEMBER') AND rolname <> $1 AS owner_member
               FROM pg_roles WHERE rolname = ANY($2::text[])""",
            OWNER,
            [OWNER, *RUNTIME_ROLES],
        )
        return {r["rolname"]: (r["rolsuper"], r["rolbypassrls"], r["rolinherit"], r["owner_member"]) for r in rows}
    finally:
        await connection.close()


def test_the_roles_exist_with_least_privilege() -> None:
    attributes = asyncio.run(_attributes())

    assert attributes[OWNER][:2] == (False, False)
    for role in RUNTIME_ROLES:
        assert attributes[role] == (False, False, False, False), role


def test_the_bootstrap_is_idempotent() -> None:
    before = asyncio.run(_attributes())
    settings = load_settings(local_database_role=ADMIN)

    asyncio.run(bootstrap_database(settings, local_passwords()))
    asyncio.run(bootstrap_database(settings, local_passwords()))

    assert asyncio.run(_attributes()) == before


def test_the_api_connects_with_its_own_role() -> None:
    settings = load_settings()
    assert settings.pg_user == API and settings.pg_password is not None

    async def whoami() -> str:
        connection = await asyncpg.connect(
            host=settings.pg_host,
            port=settings.pg_port,
            user=settings.pg_user,
            password=settings.pg_password.get_secret_value() if settings.pg_password else "",
            database=settings.pg_database,
        )
        try:
            return str(await connection.fetchval("SELECT current_user"))
        finally:
            await connection.close()

    assert asyncio.run(whoami()) == API
