"""Apply the ClickHouse migrations (horizon.core.clickhouse_migrations) as the ClickHouse administrator.

    python -m horizon.entrypoints.clickhouse_migrate [--wait-for-inserts | --service-users | --renew-support-users]

`make migrate` runs it locally after the PostgreSQL migrations. Without ClickHouse settings it does nothing.

With `--service-users`, and always in the local environments, it then makes the two users that are no tenant's, each
when there is none: the one that makes the users of new tenants (ADR-0031) and the one of retention. Only that asks the
key service. A deploy asks for it where the provisioner is on; elsewhere the operator's jobs make tenants' users.

It always makes the two users of support access (ADR-0034) and keeps their passwords in PostgreSQL, whose migrations run
first. `--renew-support-users` gives them new passwords; the next run without it retires the ones before.

`--wait-for-inserts` migrates nothing: it waits until the inserts that stopped projection workers left running have
ended (horizon.core.clickhouse_inserts). A deploy's migration Job runs it first. It fails when they do not end in time
and when ClickHouse does not answer or, outside the local environments, is not configured, so nothing is migrated.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from horizon.core.clickhouse import (
    ClickHouse,
    ClickHouseError,
    Credentials,
    TenantIdentities,
    admin_credentials,
    ensure_service_users,
)
from horizon.core.clickhouse_inserts import InsertsStillRunning, wait_for_inserts
from horizon.core.clickhouse_migrations import MigrationError, migrate
from horizon.core.clickhouse_support import ensure_support_users
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN
from horizon.core.platform.key_service import KeyServiceError
from horizon.core.settings import Settings, SettingsError, load_settings


async def _migrate(
    clickhouse: ClickHouse, admin: Credentials, settings: Settings, *, service_users: bool, renew: bool
) -> list[str]:
    engine = create_database_engine(settings)
    try:
        applied = await migrate(clickhouse, admin, cluster=settings.ch_cluster)
        await ensure_support_users(clickhouse, admin, engine, renew=renew)
        if service_users:
            identities = TenantIdentities.from_settings(settings)
            assert identities is not None  # noqa: S101 - the settings refuse HORIZON_CH_URL without its key
            await ensure_service_users(clickhouse, admin, identities)
        return applied
    finally:
        await engine.dispose()
        await clickhouse.aclose()


async def _wait(clickhouse: ClickHouse, admin: Credentials, cluster: str | None) -> int:
    try:
        return await wait_for_inserts(clickhouse, admin, cluster=cluster)
    finally:
        await clickhouse.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="horizon.entrypoints.clickhouse_migrate")
    does = parser.add_mutually_exclusive_group()
    does.add_argument("--wait-for-inserts", action="store_true", help="wait for stopped workers' inserts only")
    does.add_argument("--service-users", action="store_true", help="also make the users that are no tenant's")
    does.add_argument("--renew-support-users", action="store_true", help="also new passwords for support's users")
    arguments = parser.parse_args(argv)
    waits = arguments.wait_for_inserts
    try:
        settings = load_settings(local_database_role=ADMIN)
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    clickhouse = ClickHouse.from_settings(settings)
    admin = admin_credentials(settings)
    if clickhouse is None:
        if waits and not settings.is_local:  # a deploy never goes on as if nothing ran
            print("configuration: set HORIZON_CH_URL: running inserts cannot be looked for", file=sys.stderr)
            return 2
        print("ClickHouse is not configured (HORIZON_CH_URL): nothing to migrate")
        return 0
    if admin is None:
        print("configuration: set HORIZON_CH_ADMIN_USER and HORIZON_CH_ADMIN_PASSWORD", file=sys.stderr)
        return 2
    if not waits and not settings.database_configured:
        print("configuration: set HORIZON_PG_*: PostgreSQL keeps the logins of support access", file=sys.stderr)
        return 2
    if waits:
        try:
            ended = asyncio.run(_wait(clickhouse, admin, settings.ch_cluster))
        except (InsertsStillRunning, ClickHouseError) as error:  # neither holds a query's text
            print(f"waiting for inserts, nothing was migrated: {error}", file=sys.stderr)
            return 1
        print(
            f"ClickHouse {settings.ch_database}: {ended} insert(s) of the projection workers waited for, none is left"
        )
        return 0
    try:
        service_users = arguments.service_users or settings.is_local
        renew = arguments.renew_support_users
        applied = asyncio.run(_migrate(clickhouse, admin, settings, service_users=service_users, renew=renew))
    except ClickHouseError as error:  # its code and name only
        print(
            f"ClickHouse refused a statement of the migration job: {error}. Its administrator makes users, roles, "
            "profiles and row policies, and views with the rights of another user (SET DEFINER)",
            file=sys.stderr,
        )
        return 1
    except MigrationError as error:
        print(f"migration: {error}", file=sys.stderr)
        return 1
    except KeyServiceError as error:
        print(f"the tables are migrated, but the users that are no tenant's are not all made: {error}", file=sys.stderr)
        return 1
    print(f"ClickHouse {settings.ch_database}: " + (", ".join(applied) if applied else "up to date"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
