"""Alembic migrations in backend/migrations, configured by `[tool.alembic]` in backend/pyproject.toml.

The unit tests need no database. The integration test runs the same round trip as the `migrations` CI job on a
throwaway database of the local stack: run `make up` first, then `uv run --directory backend pytest -m integration`.
"""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import Iterator
from pathlib import Path

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError

from horizon.core.settings import load_settings

BACKEND = Path(__file__).resolve().parents[2]


def alembic_config(output: io.StringIO | None = None) -> Config:
    """The configuration the `alembic` command reads from backend/, without touching the test's logging."""
    config = Config(toml_file=str(BACKEND / "pyproject.toml"), output_buffer=output, stdout=io.StringIO())
    config.attributes["configure_logging"] = False
    return config


def test_migrations_live_in_backend_migrations() -> None:
    script = ScriptDirectory.from_config(alembic_config())

    assert Path(script.dir) == BACKEND / "migrations"
    assert len(script.get_heads()) == 1, "migrations must form one line; merge the heads"


def test_offline_upgrade_renders_sql_without_a_database() -> None:
    output = io.StringIO()

    command.upgrade(alembic_config(output), "head", sql=True)

    assert "CREATE TABLE alembic_version" in output.getvalue()


def test_deployed_environment_without_database_settings_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "dev")

    with pytest.raises(CommandError, match="HORIZON_PG_HOST"):
        command.upgrade(alembic_config(), "head")


def test_invalid_settings_stop_without_showing_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_PG_PORT", "not-a-port")

    with pytest.raises(CommandError, match="HORIZON_PG_PORT") as error:
        command.upgrade(alembic_config(), "head")
    assert "not-a-port" not in str(error.value)


# -- Integration: the round trip of the CI job, on a throwaway database -------------------------------------


async def _connect(database: str) -> asyncpg.Connection:
    settings = load_settings()
    assert settings.pg_password is not None
    return await asyncpg.connect(
        host=settings.pg_host,
        port=settings.pg_port,
        user=settings.pg_user,
        password=settings.pg_password.get_secret_value(),
        database=database,
    )


async def _execute(database: str, statement: str) -> None:
    connection = await _connect(database)
    try:
        await connection.execute(statement)
    finally:
        await connection.close()


async def _applied(database: str) -> list[str]:
    connection = await _connect(database)
    try:
        if not await connection.fetchval("SELECT to_regclass('alembic_version') IS NOT NULL"):
            return []
        return [row["version_num"] for row in await connection.fetch("SELECT version_num FROM alembic_version")]
    finally:
        await connection.close()


@pytest.fixture
def empty_database(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A new, empty database on the local stack that the migrations target; dropped after the test."""
    name = f"horizon_migrations_{uuid.uuid4().hex[:12]}"
    asyncio.run(_execute("horizon", f'CREATE DATABASE "{name}"'))
    monkeypatch.setenv("HORIZON_PG_DATABASE", name)
    yield name
    asyncio.run(_execute("horizon", f'DROP DATABASE "{name}" WITH (FORCE)'))


@pytest.mark.integration
def test_upgrade_downgrade_upgrade_on_empty_database(empty_database: str) -> None:
    config = alembic_config()
    script = ScriptDirectory.from_config(config)
    head = script.get_current_head()
    assert head is not None
    revision = script.get_revision(head)
    assert revision is not None
    previous = revision.down_revision
    assert previous is None or isinstance(previous, str), "the head must not be a merge point"

    command.upgrade(config, "head")
    assert asyncio.run(_applied(empty_database)) == [head]

    command.downgrade(config, "-1")
    assert asyncio.run(_applied(empty_database)) == ([] if previous is None else [previous])

    command.upgrade(config, "head")
    assert asyncio.run(_applied(empty_database)) == [head]
