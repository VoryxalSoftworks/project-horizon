"""Alembic migrations in backend/migrations, configured by `[tool.alembic]` in backend/pyproject.toml.

The unit tests need no database. The integration test runs the same round trip as the `migrations` CI job on a
throwaway database of the local stack: run `make up` first, then `uv run --directory backend pytest -m integration`.
"""

from __future__ import annotations

import asyncio
import io
from collections.abc import Awaitable, Callable
from pathlib import Path

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError

from horizon.core.db_roles import OWNER

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]  # the `connect` fixture


BACKEND = Path(__file__).resolve().parents[2]


def alembic_config(output: io.StringIO | None = None) -> Config:
    """The configuration the `alembic` command reads from backend/, without touching the test's logging."""
    config = Config(toml_file=str(BACKEND / "pyproject.toml"), output_buffer=output, stdout=io.StringIO())
    config.attributes["configure_logging"] = False
    return config


@pytest.mark.whole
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


async def _applied(connect: Connect, database: str) -> list[str]:
    connection = await connect(OWNER, database)
    try:
        if not await connection.fetchval("SELECT to_regclass('alembic_version') IS NOT NULL"):
            return []
        return [row["version_num"] for row in await connection.fetch("SELECT version_num FROM alembic_version")]
    finally:
        await connection.close()


@pytest.mark.integration
def test_upgrade_downgrade_upgrade_on_empty_database(empty_database: str, connect: Connect) -> None:
    config = alembic_config()
    script = ScriptDirectory.from_config(config)
    head = script.get_current_head()
    assert head is not None
    revision = script.get_revision(head)
    assert revision is not None
    previous = revision.down_revision
    assert previous is None or isinstance(previous, str), "the head must not be a merge point"

    command.upgrade(config, "head")
    assert asyncio.run(_applied(connect, empty_database)) == [head]

    command.downgrade(config, "-1")
    assert asyncio.run(_applied(connect, empty_database)) == ([] if previous is None else [previous])

    command.upgrade(config, "head")
    assert asyncio.run(_applied(connect, empty_database)) == [head]


@pytest.mark.integration
def test_the_bootstrap_takes_over_a_history_made_before_the_roles(empty_database: str, connect: Connect) -> None:
    """A local volume migrated before the roles existed keeps working: its tables pass to the owner."""
    from horizon.core.db_roles import ADMIN, bootstrap_database, local_passwords
    from horizon.core.settings import load_settings

    async def scenario() -> str:
        admin = await connect(ADMIN, empty_database)
        try:
            await admin.execute("CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY)")
        finally:
            await admin.close()
        await bootstrap_database(load_settings(local_database_role=ADMIN), local_passwords())
        owner = await connect(OWNER, empty_database)
        try:
            return str(await owner.fetchval("SELECT tableowner FROM pg_tables WHERE tablename = 'alembic_version'"))
        finally:
            await owner.close()

    assert asyncio.run(scenario()) == OWNER
    command.upgrade(alembic_config(), "head")  # the owner can now write the history


@pytest.mark.integration
def test_concurrent_bootstraps_of_different_databases_do_not_race(empty_database: str) -> None:
    """Roles are cluster-wide: bootstraps of two databases at once (parallel test sessions) must serialize."""
    from horizon.core.db_roles import ADMIN, bootstrap_database, local_passwords
    from horizon.core.settings import load_settings

    other = load_settings(local_database_role=ADMIN)
    horizon = other.model_copy(update={"pg_database": "horizon"})

    async def together() -> None:
        runs = [bootstrap_database(s, local_passwords()) for s in (other, horizon) * 4]
        await asyncio.gather(*runs)

    asyncio.run(together())
