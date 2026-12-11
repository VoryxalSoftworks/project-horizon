"""The PostgreSQL connection URL, built once from the settings so the API and the migrations agree."""

from __future__ import annotations

from sqlalchemy import URL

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
