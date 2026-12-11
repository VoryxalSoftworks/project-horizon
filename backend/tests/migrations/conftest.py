"""Throwaway databases on the local stack, prepared like `horizon` (roles bootstrapped), for migration tests."""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import asyncpg
import pytest
from alembic import command
from alembic.config import Config

from horizon.core.db_roles import ADMIN, bootstrap_database, local_password, local_passwords
from horizon.core.settings import load_settings

BACKEND = Path(__file__).resolve().parents[2]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]


async def connect_as(role: str, database: str) -> asyncpg.Connection:
    """A connection as one of the roles, with its local credentials."""
    settings = load_settings(local_database_role=role)
    return await asyncpg.connect(
        host=settings.pg_host, port=settings.pg_port, user=role, password=local_password(role), database=database
    )


async def _as_admin(statement: str) -> None:
    connection = await connect_as(ADMIN, "horizon")
    try:
        await connection.execute(statement)
    finally:
        await connection.close()


@pytest.fixture
def connect() -> Connect:
    return connect_as


@pytest.fixture
def empty_database(monkeypatch: pytest.MonkeyPatch, database_roles: None) -> Iterator[str]:
    """A new database with the roles' grants and nothing else; the migrations target it. Dropped after the test."""
    name = f"horizon_migrations_{uuid.uuid4().hex[:12]}"
    asyncio.run(_as_admin(f'CREATE DATABASE "{name}"'))
    monkeypatch.setenv("HORIZON_PG_DATABASE", name)
    asyncio.run(bootstrap_database(load_settings(local_database_role=ADMIN), local_passwords()))
    yield name
    asyncio.run(_as_admin(f'DROP DATABASE "{name}" WITH (FORCE)'))


@pytest.fixture
def migrated(empty_database: str) -> str:
    """`empty_database` at `alembic upgrade head`, run as the owner like `make migrate`."""
    config = Config(toml_file=str(BACKEND / "pyproject.toml"), stdout=io.StringIO())
    config.attributes["configure_logging"] = False
    command.upgrade(config, "head")
    return empty_database
