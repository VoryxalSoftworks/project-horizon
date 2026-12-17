"""Platform operator commands. They run as a one-off operator job (locally, `uv run`; deployed, a Kubernetes Job
with the API's database role and the ClickHouse administrator), never inside a running api or worker pod, which
refuse to start with the ClickHouse administrator (`horizon.core.clickhouse.check_runtime`).

    python -m horizon.entrypoints.admin create-tenant --slug acme --name "Acme Foods"
    python -m horizon.entrypoints.admin clickhouse-identities --tenant <id> [--tenant <id> ...] [--tenants-file F]
        [--retire-previous]

Creating a tenant first creates its organization in Keycloak (alias the slug, attribute `tenant_id`) as the
realm's client `horizon-provisioner` (HORIZON_KEYCLOAK_PROVISIONER_SECRET), then the tenant row: the same command
again, with the same slug and name, completes a creation that failed in between, or prints the tenant it made.
It also creates its ClickHouse users where ClickHouse is configured, with the ClickHouse
administrator's credentials (HORIZON_CH_ADMIN_*). `clickhouse-identities` does it again for existing tenants: after
a failed creation, for tenants made before ClickHouse, or for a rotation (`provision_tenant`): a pass with the new
HORIZON_CH_PASSWORD_VERSION, then, once every runtime has it, a pass with `--retire-previous`. Tenants are listed
explicitly, or one id per line in `--tenants-file`: the operator's own tenant inventory, since the tenants table is
readable one tenant at a time (forced RLS).

Until authentication exists this is the admin interface; `POST /v1/admin/tenants` comes with it, behind a
platform-admin role.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

import httpx

from horizon.core.clickhouse import ClickHouse, ClickHouseError, TenantIdentities, admin_credentials, provision_tenant
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN
from horizon.core.settings import Settings, SettingsError, load_settings
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy import api as tenancy

_IDENTITY_TIMEOUT = 10.0  # seconds per call to Keycloak's admin API


async def _create_tenant(settings: Settings, slug: str, name: str) -> tenancy.Tenant:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.create_tenant(
                UnitOfWork(engine),
                slug=slug,
                name=name,
                actor=Actor.operator("create-tenant"),
                organizations=tenancy.KeycloakOrganizations.from_settings(settings, http),
            )
    finally:
        await engine.dispose()


async def _provision(settings: Settings, tenant_ids: Sequence[UUID], *, keep_previous: bool = True) -> None:
    """The tenants' ClickHouse users. Raises `SettingsError` when ClickHouse or its administrator is not set."""
    clickhouse = ClickHouse.from_settings(settings)
    identities = TenantIdentities.from_settings(settings)
    admin = admin_credentials(settings)
    if clickhouse is None or identities is None or admin is None:
        raise SettingsError("set HORIZON_CH_URL, HORIZON_CH_KEY, HORIZON_CH_ADMIN_USER and HORIZON_CH_ADMIN_PASSWORD")
    try:
        for tenant_id in tenant_ids:
            await provision_tenant(clickhouse, admin, identities, tenant_id, keep_previous=keep_previous)
    finally:
        await clickhouse.aclose()


def _clickhouse_settings() -> Settings:
    """The administrator's settings: locally, only the `admin` role gets the ClickHouse administrator."""
    return load_settings(local_database_role=ADMIN)


def _read_ids(path: Path | None) -> list[UUID]:
    if path is None:
        return []
    return [UUID(line.strip()) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m horizon.entrypoints.admin", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-tenant", help="create an active tenant")
    create.add_argument("--slug", required=True, help="3 to 40 of a-z, 0-9 and -, starting with a letter")
    create.add_argument("--name", required=True, help="the company name, 1 to 200 characters")
    identities = commands.add_parser("clickhouse-identities", help="create or update tenants' ClickHouse users")
    identities.add_argument("--tenant", type=UUID, action="append", default=[], help="a tenant id; repeatable")
    identities.add_argument("--tenants-file", type=Path, help="a file of tenant ids, one per line")
    identities.add_argument(
        "--retire-previous", action="store_true", help="accept only the current password version (a rotation's end)"
    )
    arguments = parser.parse_args(argv)

    if arguments.command == "clickhouse-identities":
        try:
            tenant_ids = [*arguments.tenant, *_read_ids(arguments.tenants_file)]
        except ValueError:
            print("clickhouse-identities: a line of the tenants file is not a tenant id", file=sys.stderr)
            return 2
        if not tenant_ids:
            print("clickhouse-identities: name tenants with --tenant or --tenants-file", file=sys.stderr)
            return 2
        try:
            asyncio.run(_provision(_clickhouse_settings(), tenant_ids, keep_previous=not arguments.retire_previous))
        except (SettingsError, ClickHouseError) as error:
            print(f"clickhouse: {error}", file=sys.stderr)
            return 1
        print(f"ClickHouse users ready for {len(tenant_ids)} tenant(s)")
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
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    except tenancy.TenancyError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1
    except RuntimeError as error:  # the identity provider refused the provisioning client: its secret or roles
        print(f"identity provider: {error}", file=sys.stderr)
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
