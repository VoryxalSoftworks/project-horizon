"""Throwaway databases on the local stack, prepared like `horizon` (roles bootstrapped), for migration tests."""

from __future__ import annotations

import asyncio
import io
import os
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from local_database import BACKEND, Connect, connect_as

from horizon.core.clickhouse import ClickHouse, Credentials, admin_credentials, identifier
from horizon.core.clickhouse_migrations import migrate
from horizon.core.db_roles import ADMIN, bootstrap_database, local_passwords
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.synthetic import resolve, write_dataset


async def _as_admin(statement: str) -> None:
    connection = await connect_as(ADMIN, "horizon")
    try:
        await connection.execute(statement)
    finally:
        await connection.close()


@pytest.fixture
def connect() -> Connect:
    return connect_as


def _new_name() -> str:
    return f"horizon_migrations_{uuid.uuid4().hex[:12]}"


def _create_database(monkeypatch: pytest.MonkeyPatch, name: str, template: str = "template1") -> None:
    """A new database with the roles' grants, which HORIZON_* then names."""
    asyncio.run(_as_admin(f'CREATE DATABASE "{name}" TEMPLATE "{template}"'))
    monkeypatch.setenv("HORIZON_PG_DATABASE", name)
    # On a copy too: what a role may do with a database, and its settings there, are not copied.
    asyncio.run(bootstrap_database(load_settings(local_database_role=ADMIN), local_passwords()))


def _drop_database(name: str) -> None:
    asyncio.run(_as_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


@pytest.fixture
def empty_database(monkeypatch: pytest.MonkeyPatch, database_roles: None) -> Iterator[str]:
    """A new database with the roles' grants and nothing else; the migrations target it. Dropped after the test."""
    name = _new_name()
    try:
        _create_database(monkeypatch, name)
        yield name
    finally:
        _drop_database(name)


@pytest.fixture(scope="session")
def migrated_template(database_roles: None) -> Iterator[str]:
    """A database at `alembic upgrade head`, run as the owner like `make migrate`. Migrated once: the tests that
    need a migrated database copy it, which takes a tenth of the time. Nothing connects to it afterwards."""
    name = _new_name()
    try:
        with pytest.MonkeyPatch.context() as monkeypatch:  # as `database_roles`: each test's own cleaning runs later
            for variable in list(os.environ):
                if variable.upper().startswith("HORIZON_") and variable != "HORIZON_OTLP_ENDPOINT":
                    monkeypatch.delenv(variable)
            _create_database(monkeypatch, name)
            config = Config(toml_file=str(BACKEND / "pyproject.toml"), stdout=io.StringIO())
            config.attributes["configure_logging"] = False
            command.upgrade(config, "head")
        yield name
    finally:
        _drop_database(name)


@contextmanager
def _migrated_copy(monkeypatch: pytest.MonkeyPatch, template: str) -> Iterator[str]:
    name = _new_name()
    try:
        _create_database(monkeypatch, name, template)
        yield name
    finally:
        _drop_database(name)


@pytest.fixture
def migrated(monkeypatch: pytest.MonkeyPatch, migrated_template: str) -> Iterator[str]:
    """A new database at the latest migration. Dropped after the test."""
    with _migrated_copy(monkeypatch, migrated_template) as name:
        yield name


@pytest.fixture(scope="module")
def sd2(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """The synthetic Protheus sales extract (SD2), as a tenant would export it."""
    out = tmp_path_factory.mktemp("synthetic")
    write_dataset(resolve("tiny"), out)
    return (Path(out) / "erp/SD2.csv").read_bytes()


@contextmanager
def _lake_tenants() -> Iterator[list[TenantContext]]:
    created: list[TenantContext] = []
    yield created
    settings = load_settings(local_database_role=ADMIN)
    admin = ObjectStorage.from_settings(settings)._client
    for context in created:
        root = f"tenant={context.tenant_id}/"
        for page in admin.get_paginator("list_object_versions").paginate(Bucket=settings.s3_bucket, Prefix=root):
            for entry in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
                admin.delete_object(Bucket=settings.s3_bucket, Key=entry["Key"], VersionId=entry["VersionId"])


@pytest.fixture
def tenants(local_lake: None) -> Iterator[list[TenantContext]]:
    """Tenants a test creates; their lake prefixes are emptied afterwards."""
    with _lake_tenants() as created:
        yield created


async def _drop_clickhouse(clickhouse: ClickHouse, admin: Credentials, database: str) -> None:
    """The database and everything named after it: its tenants' users, row policies, roles and profiles."""
    named = ("reader", "batch", "retention", "tenant_users", "support", "support_writer")
    roles = [f"{database}_{name}" for name in named]
    users = await clickhouse.query(
        admin,
        "SELECT DISTINCT user_name FROM system.role_grants "
        "WHERE granted_role_name IN {roles:Array(String)} AND user_name IS NOT NULL "
        "UNION DISTINCT SELECT name FROM system.users WHERE startsWith(name, {support:String})",  # the views' two
        {"roles": roles, "support": f"{database}_support"},
    )
    # First: a user whose rights a view has cannot be dropped before the view. Waiting for the whole database would take
    # half a minute.
    views = await clickhouse.query(
        admin,
        "SELECT name FROM system.tables WHERE database = {db:String} AND engine = 'View'",
        {"db": database},
        in_database=False,
    )
    for row in views:
        view = f"{database}.{identifier(str(row['name']))}"
        await clickhouse.execute(admin, f"DROP VIEW IF EXISTS {view}", in_database=False)
    await clickhouse.execute(admin, f"DROP DATABASE IF EXISTS {database}", in_database=False)
    for row in users:
        await clickhouse.execute(admin, f"DROP USER IF EXISTS {identifier(str(row['user_name']))}", in_database=False)
    policies = await clickhouse.query(
        admin,
        "SELECT short_name, table FROM system.row_policies WHERE database = {db:String}",
        {"db": database},
        in_database=False,
    )
    for row in policies:
        name, table = identifier(str(row["short_name"])), str(row["table"])
        table = identifier(table) if table not in ("", "*") else "*"  # a policy of the whole database
        await clickhouse.execute(admin, f"DROP ROW POLICY IF EXISTS {name} ON {database}.{table}", in_database=False)
    for role in roles:
        await clickhouse.execute(admin, f"DROP ROLE IF EXISTS {role}", in_database=False)
    for profile in ("interactive", "batch", "retention", "support", "support_writer"):
        profile = f"{database}_{profile}"
        await clickhouse.execute(admin, f"DROP SETTINGS PROFILE IF EXISTS {profile}", in_database=False)


@contextmanager
def _projection_database(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    name = f"horizon_t_{uuid.uuid4().hex[:12]}"
    monkeypatch.setenv("HORIZON_CH_DATABASE", name)
    settings = load_settings(local_database_role=ADMIN)
    admin = admin_credentials(settings)
    assert admin is not None

    async def run(work: Callable[[ClickHouse], Awaitable[object]]) -> None:
        clickhouse = ClickHouse.from_settings(settings)
        assert clickhouse is not None
        try:
            await work(clickhouse)
        finally:
            await clickhouse.aclose()

    asyncio.run(run(lambda clickhouse: migrate(clickhouse, admin)))
    try:
        yield name
    finally:
        asyncio.run(run(lambda clickhouse: _drop_clickhouse(clickhouse, admin, name)))


@pytest.fixture
def clickhouse_database(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A throwaway ClickHouse database at the latest migration, which HORIZON_CH_DATABASE then names, with its
    roles and profiles. Dropped after the test with every user of its roles."""
    with _projection_database(monkeypatch) as name:
        yield name


@dataclass(frozen=True)
class FileStack:
    """What `migrated`, `clickhouse_database` and `tenants` give one test, kept for a whole file."""

    database: str
    clickhouse_database: str
    tenants: list[TenantContext]
    monkeypatch: pytest.MonkeyPatch


@pytest.fixture(scope="module")
def file_stack(migrated_template: str, local_lake: None, file_temporal_namespace: str) -> Iterator[FileStack]:
    """Databases and tenants the tests of one file share, for a scenario too slow to build for each of them.

    HORIZON_* names them only while the file's own module fixtures run: each test starts from the local defaults
    (`_clean_horizon_environment`). So a module fixture opens every client, and tests load no settings.
    """
    with pytest.MonkeyPatch.context() as monkeypatch:
        for variable in list(os.environ):
            if variable.upper().startswith("HORIZON_") and variable != "HORIZON_OTLP_ENDPOINT":
                monkeypatch.delenv(variable)
        monkeypatch.setenv("HORIZON_TEMPORAL_NAMESPACE", file_temporal_namespace)
        with (
            _migrated_copy(monkeypatch, migrated_template) as database,
            _projection_database(monkeypatch) as projections,
            _lake_tenants() as created,
        ):
            yield FileStack(database, projections, created, monkeypatch)
