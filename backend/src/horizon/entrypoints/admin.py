"""Platform operator commands, run where the API's database credentials are (locally, or in an api pod).

    python -m horizon.entrypoints.admin create-tenant --slug acme --name "Acme Foods"
    python -m horizon.entrypoints.admin clickhouse-identities --tenant <id> [--tenant <id> ...]

Creating a tenant also creates its ClickHouse users where ClickHouse is configured, with the ClickHouse
administrator's credentials (HORIZON_CH_ADMIN_*). `clickhouse-identities` does it again for existing tenants: after
a failed creation, for tenants made before ClickHouse, or after a new HORIZON_CH_PASSWORD_VERSION (a rotation).

Until authentication exists this is the admin interface; `POST /v1/admin/tenants` comes with it, behind a
platform-admin role.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from uuid import UUID

from horizon.core.clickhouse import ClickHouse, ClickHouseError, TenantIdentities, admin_credentials, provision_tenant
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN
from horizon.core.settings import Settings, SettingsError, load_settings
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy import api as tenancy


async def _create_tenant(settings: Settings, slug: str, name: str) -> tenancy.Tenant:
    engine = create_database_engine(settings)
    try:
        return await tenancy.create_tenant(
            UnitOfWork(engine), slug=slug, name=name, actor=Actor.operator("create-tenant")
        )
    finally:
        await engine.dispose()


async def _provision(settings: Settings, tenant_ids: Sequence[UUID]) -> None:
    """The tenants' ClickHouse users. Raises `SettingsError` when ClickHouse or its administrator is not set."""
    clickhouse = ClickHouse.from_settings(settings)
    identities = TenantIdentities.from_settings(settings)
    admin = admin_credentials(settings)
    if clickhouse is None or identities is None or admin is None:
        raise SettingsError("set HORIZON_CH_URL, HORIZON_CH_KEY, HORIZON_CH_ADMIN_USER and HORIZON_CH_ADMIN_PASSWORD")
    try:
        for tenant_id in tenant_ids:
            await provision_tenant(clickhouse, admin, identities, tenant_id)
    finally:
        await clickhouse.aclose()


def _clickhouse_settings() -> Settings:
    """The administrator's settings: locally, only the `admin` role gets the ClickHouse administrator."""
    return load_settings(local_database_role=ADMIN)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m horizon.entrypoints.admin", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-tenant", help="create an active tenant")
    create.add_argument("--slug", required=True, help="3 to 40 of a-z, 0-9 and -, starting with a letter")
    create.add_argument("--name", required=True, help="the company name, 1 to 200 characters")
    identities = commands.add_parser("clickhouse-identities", help="create or update tenants' ClickHouse users")
    identities.add_argument("--tenant", type=UUID, action="append", required=True, help="a tenant id; repeatable")
    arguments = parser.parse_args(argv)

    if arguments.command == "clickhouse-identities":
        try:
            asyncio.run(_provision(_clickhouse_settings(), arguments.tenant))
        except (SettingsError, ClickHouseError) as error:
            print(f"clickhouse: {error}", file=sys.stderr)
            return 1
        print(f"ClickHouse users ready for {len(arguments.tenant)} tenant(s)")
        return 0

    try:
        settings = load_settings()
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    if not settings.database_configured:
        print("configuration: the database is not configured (HORIZON_PG_*)", file=sys.stderr)
        return 2
    try:
        tenant = asyncio.run(_create_tenant(settings, arguments.slug, arguments.name))
    except tenancy.TenancyError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1
    print(f"tenant created: {tenant.id} ({tenant.slug})")
    clickhouse = _clickhouse_settings()
    if clickhouse.ch_url is None:
        return 0
    try:
        asyncio.run(_provision(clickhouse, [tenant.id]))
    except (SettingsError, ClickHouseError) as error:
        print(f"clickhouse: {error}; run clickhouse-identities --tenant {tenant.id}", file=sys.stderr)
        return 1
    print("ClickHouse users created")
    return 0


if __name__ == "__main__":
    sys.exit(main())
