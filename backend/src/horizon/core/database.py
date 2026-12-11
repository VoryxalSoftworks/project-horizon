"""The PostgreSQL connection URL and engine, built from the settings so every process agrees."""

from __future__ import annotations

from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from horizon.core.settings import Settings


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
    return create_async_engine(
        database_url(settings),
        pool_size=settings.pg_pool_size,
        max_overflow=settings.pg_pool_max_overflow,
        pool_timeout=settings.pg_pool_timeout_seconds,
        pool_pre_ping=True,  # a connection the server or a failover closed is replaced, not handed out
        # Sent as startup parameters: a transaction-mode PgBouncer in front would need them in its own
        # configuration instead (ignore_startup_parameters), or as role defaults (ALTER ROLE ... SET).
        connect_args={
            "server_settings": {
                "statement_timeout": str(settings.pg_statement_timeout_ms),
                "idle_in_transaction_session_timeout": str(settings.pg_idle_in_transaction_timeout_ms),
            }
        },
    )
