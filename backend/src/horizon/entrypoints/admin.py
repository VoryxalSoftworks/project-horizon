"""Platform operator commands. They run as a one-off operator job (locally, `uv run`; deployed, a Kubernetes Job
with the API's database role and the ClickHouse administrator), never inside a running api or worker pod, which
refuse to start with the ClickHouse administrator (`horizon.core.clickhouse.check_runtime`).

    python -m horizon.entrypoints.admin create-tenant --slug acme --name "Acme Foods"
    python -m horizon.entrypoints.admin clickhouse-identities --tenant <id> [--tenant <id> ...] [--tenants-file F]
        [--retire-previous]
    python -m horizon.entrypoints.admin set-plan --tenant <id> --plan essencial [--active-series-limit N]
    python -m horizon.entrypoints.admin billing-enroll --tenant <id> [--tenant <id> ...] [--tenants-file F]

Creating a tenant also creates its ClickHouse users where ClickHouse is configured, with the ClickHouse
administrator's credentials (HORIZON_CH_ADMIN_*). `clickhouse-identities` does it again for existing tenants: after
a failed creation, for tenants made before ClickHouse, or for a rotation (`provision_tenant`): a pass with the new
HORIZON_CH_PASSWORD_VERSION, then, once every runtime has it, a pass with `--retire-previous`. Tenants are listed
explicitly, or one id per line in `--tenants-file`: the operator's own tenant inventory, since the tenants table is
readable one tenant at a time (forced RLS).

Creating a tenant also enrols it in the daily usage job (issue #113); `billing-enroll` does it for tenants made
before it, and `set-plan` puts a tenant on a plan (pricing §3), with a negotiated active series limit if given.

Until authentication exists this is the admin interface; `POST /v1/admin/tenants` comes with it, behind a
platform-admin role.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from horizon.core.clickhouse import ClickHouse, ClickHouseError, TenantIdentities, admin_credentials, provision_tenant
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN
from horizon.core.settings import Settings, SettingsError, load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.billing import api as billing
from horizon.modules.tenancy import api as tenancy


async def _create_tenant(settings: Settings, slug: str, name: str) -> tenancy.Tenant:
    engine = create_database_engine(settings)
    try:
        unit_of_work = UnitOfWork(engine)
        tenant = await tenancy.create_tenant(unit_of_work, slug=slug, name=name, actor=Actor.operator("create-tenant"))
        await billing.enroll(unit_of_work, TenantContext(tenant.id), now=datetime.now(UTC))
        return tenant
    finally:
        await engine.dispose()


async def _set_plan(settings: Settings, tenant_id: UUID, plan: str, active_series_limit: int | None) -> None:
    engine = create_database_engine(settings)
    try:
        await billing.set_plan(
            UnitOfWork(engine),
            TenantContext(tenant_id),
            plan,
            active_series_limit=active_series_limit,
            actor=Actor.operator("set-plan"),
            now=datetime.now(UTC),
        )
    finally:
        await engine.dispose()


async def _enroll(settings: Settings, tenant_ids: Sequence[UUID]) -> None:
    engine = create_database_engine(settings)
    try:
        for tenant_id in tenant_ids:
            await billing.enroll(UnitOfWork(engine), TenantContext(tenant_id), now=datetime.now(UTC))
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


def _billing_command(arguments: argparse.Namespace) -> int:
    try:
        tenant_ids = (
            [arguments.tenant]
            if arguments.command == "set-plan"
            else [*arguments.tenant, *_read_ids(arguments.tenants_file)]
        )
        settings = load_settings()
    except ValueError:
        print(f"{arguments.command}: a line of the tenants file is not a tenant id", file=sys.stderr)
        return 2
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    if not tenant_ids:
        print(f"{arguments.command}: name tenants with --tenant or --tenants-file", file=sys.stderr)
        return 2
    if not settings.database_configured:
        print("configuration: the database is not configured (HORIZON_PG_*)", file=sys.stderr)
        return 2
    try:
        if arguments.command == "set-plan":
            asyncio.run(_set_plan(settings, arguments.tenant, arguments.plan, arguments.active_series_limit))
            print(f"tenant {arguments.tenant} is on {arguments.plan}")
        else:
            asyncio.run(_enroll(settings, tenant_ids))
            print(f"daily usage due for {len(tenant_ids)} tenant(s)")
    except billing.BillingError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1
    return 0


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
    plan = commands.add_parser("set-plan", help="put a tenant on a plan")
    plan.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    plan.add_argument("--plan", required=True, choices=sorted(billing.PLANS), help="the plan (pricing §3)")
    plan.add_argument("--active-series-limit", type=int, help="a negotiated limit in place of the plan's")
    enroll = commands.add_parser("billing-enroll", help="make tenants' daily usage job due")
    enroll.add_argument("--tenant", type=UUID, action="append", default=[], help="a tenant id; repeatable")
    enroll.add_argument("--tenants-file", type=Path, help="a file of tenant ids, one per line")
    arguments = parser.parse_args(argv)

    if arguments.command in ("set-plan", "billing-enroll"):
        return _billing_command(arguments)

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
