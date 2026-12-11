"""The PostgreSQL connection URL and engine, built from the settings so every process agrees."""

from __future__ import annotations

from typing import Any

from sqlalchemy import URL, event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from horizon.core.settings import Settings

POOL_RECYCLE_SECONDS = 1800


def database_url(settings: Settings) -> URL:
    """The asyncpg URL of the configured database. Its string form hides the password."""
    assert settings.pg_password is not None, "only called when the database is configured"
    return URL.create(
        "postgresql+asyncpg",
        username=settings.pg_user,
        password=settings.pg_password.get_secret_value(),
        host=settings.pg_host,
        port=settings.pg_port,
        database=settings.pg_database,
    )


def create_database_engine(settings: Settings) -> AsyncEngine:
    """The one engine of a process: a bounded pool, and server-side timeouts on every connection.

    Create it once at start-up and dispose of it on shutdown. Tenant queries go through
    `horizon.core.unit_of_work.UnitOfWork`, never through the engine directly.
    """
    engine = create_async_engine(
        database_url(settings),
        pool_size=settings.pg_pool_size,
        max_overflow=settings.pg_pool_max_overflow,
        pool_timeout=settings.pg_pool_timeout_seconds,
        # No pool_pre_ping: it costs a round trip on every checkout, about 40 % of a short tenant transaction
        # on the local stack. Instead, `_replace_closed_connections` drops a connection the server already
        # closed, at no cost. A connection that dies unseen fails one statement, and SQLAlchemy then replaces
        # every older connection of the pool. Recycling renews connections after a failover or DNS change.
        pool_recycle=POOL_RECYCLE_SECONDS,
        hide_parameters=True,  # errors and logs show the SQL, never the values: those are the tenant's data
        # Sent as startup parameters: a transaction-mode PgBouncer in front would need them in its own
        # configuration instead (ignore_startup_parameters), or as role defaults (ALTER ROLE ... SET).
        connect_args={
            "server_settings": {
                "statement_timeout": str(settings.pg_statement_timeout_ms),
                "idle_in_transaction_session_timeout": str(settings.pg_idle_in_transaction_timeout_ms),
            }
        },
    )
    event.listen(engine.sync_engine, "checkout", _replace_closed_connections)
    return engine


def _replace_closed_connections(dbapi_connection: Any, record: object, proxy: object) -> None:  # noqa: ANN401 - DBAPI
    """Refuse a pooled connection whose socket the server closed (restart, failover, idle timeout); the pool
    then opens a new one. asyncpg already knows it is closed, so this asks no question of the server."""
    if dbapi_connection.driver_connection.is_closed():
        raise DisconnectionError("the server closed this pooled connection")
