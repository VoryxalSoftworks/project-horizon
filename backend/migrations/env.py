"""Alembic environment: runs the migrations against the database the `HORIZON_PG_*` settings name.

The same command runs locally (`make migrate`), in CI and as the pre-deploy job; only the environment changes.
In the local environments the settings default to the local stack. A deployed environment must set
`HORIZON_PG_HOST`, `HORIZON_PG_USER` and `HORIZON_PG_PASSWORD`, or the command stops.
"""

from __future__ import annotations

import asyncio

from alembic import context
from alembic.util import CommandError
from sqlalchemy import URL, pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from horizon.core.database import database_url
from horizon.core.db_roles import OWNER
from horizon.core.logging import configure_logging
from horizon.core.settings import ENV_PREFIX, SettingsError, load_settings

config = context.config


def configured_url() -> URL:
    try:
        settings = load_settings(local_database_role=OWNER)  # migrations run as the owner, the only DDL role
    except SettingsError as exc:
        raise CommandError(str(exc)) from None
    if not settings.database_configured:
        names = ", ".join(f"{ENV_PREFIX}{name}" for name in ("PG_HOST", "PG_USER", "PG_PASSWORD"))
        raise CommandError(f"the database is not configured in {settings.environment!r}; set {names}")
    # Tests run Alembic in-process and keep their own logging.
    if config.attributes.get("configure_logging", True):
        configure_logging(level=settings.log_level, environment=settings.environment)
    return database_url(settings)


def run_migrations_offline(url: URL) -> None:
    """`--sql`: write the SQL to the output instead of connecting."""
    context.configure(url=url, literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, transaction_per_migration=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online(url: URL) -> None:
    engine = create_async_engine(url, poolclass=pool.NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline(configured_url())
else:
    asyncio.run(run_migrations_online(configured_url()))
