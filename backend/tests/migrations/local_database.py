"""Connections to the databases of the local stack, for the fixtures and the tests of the migrations.

Not in `conftest.py`: other directories have one too, and an import by that name finds whichever pytest loaded last."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import asyncpg

from horizon.core.db_roles import local_password
from horizon.core.settings import load_settings

BACKEND = Path(__file__).resolve().parents[2]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]


async def connect_as(role: str, database: str) -> asyncpg.Connection:
    """A connection as one of the roles, with its local credentials."""
    settings = load_settings(local_database_role=role)
    return await asyncpg.connect(
        host=settings.pg_host, port=settings.pg_port, user=role, password=local_password(role), database=database
    )
