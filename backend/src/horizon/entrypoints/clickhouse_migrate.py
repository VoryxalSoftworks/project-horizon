"""Apply the ClickHouse migrations (horizon.core.clickhouse_migrations) as the ClickHouse administrator.

    python -m horizon.entrypoints.clickhouse_migrate

`make migrate` runs it locally after the PostgreSQL migrations. Without ClickHouse settings it does nothing.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence

from horizon.core.clickhouse import ClickHouse, Credentials, admin_credentials
from horizon.core.clickhouse_migrations import MigrationError, migrate
from horizon.core.db_roles import ADMIN
from horizon.core.settings import SettingsError, load_settings


async def _migrate(clickhouse: ClickHouse, admin: Credentials, cluster: str | None) -> list[str]:
    try:
        return await migrate(clickhouse, admin, cluster=cluster)
    finally:
        await clickhouse.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    del argv
    try:
        settings = load_settings(local_database_role=ADMIN)
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    clickhouse = ClickHouse.from_settings(settings)
    admin = admin_credentials(settings)
    if clickhouse is None:
        print("ClickHouse is not configured (HORIZON_CH_URL): nothing to migrate")
        return 0
    if admin is None:
        print("configuration: set HORIZON_CH_ADMIN_USER and HORIZON_CH_ADMIN_PASSWORD", file=sys.stderr)
        return 2
    try:
        applied = asyncio.run(_migrate(clickhouse, admin, settings.ch_cluster))
    except MigrationError as error:
        print(f"migration: {error}", file=sys.stderr)
        return 1
    print(f"ClickHouse {settings.ch_database}: " + (", ".join(applied) if applied else "up to date"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
