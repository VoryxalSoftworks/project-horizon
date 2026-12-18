"""Platform operator commands. They run as a one-off operator job (locally, `uv run`; deployed, a Kubernetes Job
with the API's database role and the ClickHouse administrator), never inside a running api or worker pod, which
refuse to start with the ClickHouse administrator (`horizon.core.clickhouse.check_runtime`).

    python -m horizon.entrypoints.admin create-tenant --slug acme --name "Acme Foods"
    python -m horizon.entrypoints.admin clickhouse-identities --tenant <id> [--tenant <id> ...] [--tenants-file F]
        [--retire-previous]
    python -m horizon.entrypoints.admin audit-seal --tenant <id> [...] [--tenants-file F]
    python -m horizon.entrypoints.admin audit-check --tenant <id> [...] [--tenants-file F] --from YYYY-MM-DD
        [--to YYYY-MM-DD]

Creating a tenant also creates its ClickHouse users where ClickHouse is configured, with the ClickHouse
administrator's credentials (HORIZON_CH_ADMIN_*). `clickhouse-identities` does it again for existing tenants: after
a failed creation, for tenants made before ClickHouse, or for a rotation (`provision_tenant`): a pass with the new
HORIZON_CH_PASSWORD_VERSION, then, once every runtime has it, a pass with `--retire-previous`. Tenants are listed
explicitly, or one id per line in `--tenants-file`: the operator's own tenant inventory, since the tenants table is
readable one tenant at a time (forced RLS).

`audit-seal` seals the tenants' closed audit days that have no digest yet, and `audit-check` compares a period of
their log with the digests (08 §10). Both run as the audit worker: its database role (`audit_rt`) and the audit
bucket's identity. The operator names the tenants, as for `clickhouse-identities`. `audit-check` prints one line
per finding, as `<tenant> <day> <kind> [<event id>]`, and exits with 1 when it finds anything. A tenant that
fails is named on stderr, the others still run, and the command exits with 1.

Until authentication exists this is the admin interface; `POST /v1/admin/tenants` comes with it, behind a
platform-admin role.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID

from horizon.core.clickhouse import ClickHouse, ClickHouseError, TenantIdentities, admin_credentials, provision_tenant
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN, AUDITOR
from horizon.core.operator_context import operator_tenant_context
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import Settings, SettingsError, load_settings
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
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


async def _audit(settings: Settings, tenant_ids: Sequence[UUID], period: tuple[date, date] | None) -> bool:
    """Seal (`period` None) or check the tenants' audit days. True when every tenant ran and nothing was found."""
    engine = create_database_engine(settings)
    storage = ObjectStorage.from_settings(settings)
    digests = audit.DigestStore(storage, lock_days=settings.audit_lock_days, versioned=settings.object_retention)
    clean = True
    try:
        for tenant_id in tenant_ids:
            context, now = operator_tenant_context(tenant_id), datetime.now(UTC)
            try:
                if period is None:
                    result = await audit.seal_pending(UnitOfWork(engine), digests, context, now=now)
                    print(f"{tenant_id} sealed {len(result.sealed)} day(s), through {result.through or '-'}")
                    continue
                findings = await audit.check_period(UnitOfWork(engine), digests, context, *period, now=now)
            except Exception as error:  # noqa: BLE001 - one tenant's failure must not stop the others
                print(f"{tenant_id} failed: {type(error).__name__}", file=sys.stderr)
                clean = False
                continue
            for finding in findings:
                clean = False
                event = "" if finding.event_id is None else f" {finding.event_id}"
                print(f"{finding.tenant_id} {finding.day.isoformat()} {finding.kind.value}{event}")
    finally:
        await engine.dispose()
        storage.close()
    return clean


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
    seal = commands.add_parser("audit-seal", help="seal the tenants' closed audit days into locked digests")
    check = commands.add_parser("audit-check", help="compare a period of the tenants' audit log with its digests")
    for command in (seal, check):
        command.add_argument("--tenant", type=UUID, action="append", default=[], help="a tenant id; repeatable")
        command.add_argument("--tenants-file", type=Path, help="a file of tenant ids, one per line")
    check.add_argument("--from", dest="start", type=date.fromisoformat, required=True, help="first day, UTC")
    check.add_argument("--to", dest="end", type=date.fromisoformat, help="last day, UTC (default: the last sealed)")
    arguments = parser.parse_args(argv)

    if arguments.command in {"audit-seal", "audit-check"}:
        try:
            tenant_ids = [*arguments.tenant, *_read_ids(arguments.tenants_file)]
        except ValueError:
            print(f"{arguments.command}: a line of the tenants file is not a tenant id", file=sys.stderr)
            return 2
        if not tenant_ids:
            print(f"{arguments.command}: name tenants with --tenant or --tenants-file", file=sys.stderr)
            return 2
        try:
            settings = load_settings(local_database_role=AUDITOR)
        except SettingsError as error:
            print(f"configuration: {error}", file=sys.stderr)
            return 2
        period = None if arguments.command == "audit-seal" else (arguments.start, arguments.end or date.max)
        return 0 if asyncio.run(_audit(settings, tenant_ids, period)) else 1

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
