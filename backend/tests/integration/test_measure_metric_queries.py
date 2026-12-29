"""TEMPORARY (issue #563): times metric queries on 2 million series on CI's machine, and always fails with the report. It
is removed before the pull request is ready."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from horizon.benchmarks import grid
from horizon.core.clickhouse import ClickHouse, admin_credentials
from horizon.core.db_roles import ADMIN
from horizon.core.settings import load_settings

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_measure_two_million_series() -> None:
    size = grid.Size(2 * grid.MILLION)
    text, within = grid.report(*grid.run(5, Path(__file__).resolve().parents[2], size), size)

    async def used() -> list[str]:
        settings = load_settings(local_database_role=ADMIN)
        clickhouse, admin = ClickHouse.from_settings(settings), admin_credentials(settings)
        assert clickhouse is not None and admin is not None
        try:
            await clickhouse.execute(admin, "SYSTEM FLUSH LOGS query_log")
            rows = await clickhouse.query(
                admin,
                "SELECT toString(type) AS t, count() AS n, max(memory_usage) AS m, max(read_rows) AS r, "
                "max(query_duration_ms) AS d, any(substring(exception, 1, 200)) AS e FROM system.query_log "
                "WHERE current_database LIKE 'horizon_grid_%' AND query LIKE '%SETTINGS max_rows_to_read%' "
                "AND query NOT LIKE '%query_log%' AND type != 'QueryStart' GROUP BY t, normalized_query_hash ORDER BY m",
            )
            return [str(row) for row in rows]
        finally:
            await clickhouse.aclose()

    free = f"disk free afterwards: {shutil.disk_usage('/').free / 2**30:.0f} GiB"
    pytest.fail("\n".join(["MEASURED", text, f"within: {within}", *asyncio.run(used()), free]))
