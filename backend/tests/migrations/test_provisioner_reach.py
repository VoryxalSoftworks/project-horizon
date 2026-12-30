"""What each credential of the provisioner reads when it is used directly (issue #608, ADR-0031): no row of a tenant's
business data, in PostgreSQL or in ClickHouse. Its Keycloak client is not here: what it reaches is in the ADR.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import re
import tomllib
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from console_support import make_tenant, work_as
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from horizon.core.clickhouse import (
    ClickHouse,
    ClickHouseError,
    Credentials,
    TenantIdentities,
    admin_credentials,
    ensure_service_users,
    provision_tenant,
)
from horizon.core.db_roles import ADMIN, PROVISIONER
from horizon.core.settings import ENV_PREFIX, Settings, load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
CHART = ROOT / "infra/helm/horizon/templates/provisioner.yaml"
# What its database role may read: who the tenants are, their requests, what is due and whether their users are made.
READABLE = {"core.due_work", "tenancy.clickhouse_users", "tenancy.tenant_requests", "tenancy.tenants"}


def held() -> dict[str, str]:
    """Every value that the chart gives the process, as the local environment has it."""
    names = set(re.findall(r'(?:name: |")(HORIZON_[A-Z_]+)', CHART.read_text(encoding="utf-8")))
    settings = load_settings(local_database_role=PROVISIONER)
    values = {}
    for name in names:
        field = name.removeprefix(ENV_PREFIX).lower()
        assert field in Settings.model_fields, name
        value = getattr(settings, field)
        if value is not None:
            values[name] = value.get_secret_value() if hasattr(value, "get_secret_value") else str(value)
    assert {"HORIZON_PG_PASSWORD", "HORIZON_KEYCLOAK_PROVISIONER_SECRET"} <= set(values)
    return values


def test_no_secret_it_holds_signs_in_to_clickhouse(clickhouse_database: str) -> None:
    async def scenario() -> None:
        settings = load_settings(local_database_role=ADMIN)
        clickhouse, admin = ClickHouse.from_settings(settings), admin_credentials(settings)
        identities = TenantIdentities.from_settings(settings)
        assert clickhouse is not None and admin is not None and identities is not None
        try:
            await ensure_service_users(clickhouse, admin, identities)
            acme = uuid4()
            await provision_tenant(clickhouse, admin, identities, acme)
            theirs = [await identities.reader(acme), await identities.batch(acme)]
            theirs += [
                await identities.retention(clickhouse_database),
                await identities.tenant_users(clickhouse_database),
            ]
            for one in theirs:  # these users can be signed in to, so a refusal below is one of the password
                assert await clickhouse.query(one, "SELECT 1 AS n") == [{"n": 1}]
            # Not the administrator: here its password is the database's name, which the process is given too.
            users = [one.user for one in theirs] + [f"{clickhouse_database}_provisioner", "default"]
            for name, value in held().items():
                assert name.startswith("HORIZON_CH") is False, name
                for user in users:
                    with pytest.raises(ClickHouseError) as refused:
                        await clickhouse.query(Credentials(user, value), "SELECT 1")
                    assert refused.value.name in {"AUTHENTICATION_FAILED", "REQUIRED_PASSWORD"}, (name, user)
        finally:
            await clickhouse.aclose()

    asyncio.run(scenario())


async def readable(work: UnitOfWork, tables: list[str], context: TenantContext) -> set[str]:
    """The tables that the role reads, bound to the tenant: by a whole row, or by a column."""
    found = set()
    for table in tables:
        for what in ("*", "1", "tenant_id"):
            try:
                async with work.transaction(context) as connection:
                    await connection.execute(text(f"SELECT {what} FROM {table} LIMIT 1"))  # noqa: S608 - the catalog
            except DBAPIError:
                continue
            found.add(table)
    return found


def test_its_database_role_reads_no_business_table(
    migrated: str, connect: Callable[[str, str], Awaitable[asyncpg.Connection]]
) -> None:
    async def scenario() -> None:
        administrator = await connect(ADMIN, migrated)
        rows = await administrator.fetch(
            "SELECT n.nspname || '.' || c.relname AS name FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname <> 'information_schema' "
            "AND n.nspname NOT LIKE 'pg\\_%'"
        )
        await administrator.close()
        tables = [str(row["name"]) for row in rows]
        assert len(tables) > 80
        assert set(tables) >= READABLE
        tenants = [await make_tenant("acme"), await make_tenant("globex")]
        async with work_as(PROVISIONER) as work:
            for tenant in tenants:
                assert await readable(work, tables, tenant) == READABLE

    asyncio.run(scenario())


def test_it_cannot_say_that_users_exist(migrated: str) -> None:
    async def scenario() -> None:
        acme = await make_tenant("acme")
        async with work_as(PROVISIONER) as work:
            for statement in (
                "INSERT INTO tenancy.clickhouse_users (tenant_id) VALUES (:tenant)",
                "UPDATE tenancy.clickhouse_users SET tenant_id = :tenant",
                "DELETE FROM tenancy.clickhouse_users WHERE tenant_id = :tenant",
            ):
                with pytest.raises(DBAPIError, match="permission denied"):
                    async with work.transaction(acme) as connection:
                        await connection.execute(text(statement), {"tenant": acme.tenant_id})

    asyncio.run(scenario())


def test_the_roles_grants_are_those_of_the_list() -> None:
    """`READABLE` is what privileges.toml says, which a test compares with the database."""
    granted = tomllib.loads((ROOT / "backend/migrations/privileges.toml").read_text(encoding="utf-8"))[PROVISIONER]
    assert {name.partition("(")[0] for name, rights in granted.items() if "SELECT" in rights} == READABLE
