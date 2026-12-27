"""The wait for inserts before a deploy's migrations, against ClickHouse: which running inserts it takes (#510)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator

import pytest

from horizon.core.clickhouse import ClickHouse, Credentials, admin_credentials
from horizon.core.clickhouse_inserts import InsertsStillRunning, wait_for_inserts
from horizon.core.db_roles import ADMIN
from horizon.core.settings import load_settings

pytestmark = pytest.mark.integration


def _connect() -> tuple[ClickHouse, Credentials]:
    settings = load_settings(local_database_role=ADMIN)
    clickhouse, admin = ClickHouse.from_settings(settings), admin_credentials(settings)
    assert clickhouse is not None and admin is not None
    return clickhouse, admin


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A throwaway database's name. No database is made: a first install has none."""
    name = f"horizon_t_{uuid.uuid4().hex[:12]}"
    monkeypatch.setenv("HORIZON_CH_DATABASE", name)
    yield name

    async def drop() -> None:
        clickhouse, admin = _connect()
        await clickhouse.execute(admin, f"DROP DATABASE IF EXISTS {name}", in_database=False)
        await clickhouse.aclose()

    asyncio.run(drop())


async def _insert(clickhouse: ClickHouse, admin: Credentials, into: str, seconds: int) -> asyncio.Task[None]:
    """An insert that runs for `seconds`, already seen by the server."""
    query = f"INSERT INTO {into} SELECT sleepEachRow(1) FROM numbers({seconds}) SETTINGS max_block_size = 1"  # noqa: S608
    task = asyncio.create_task(clickhouse.execute(admin, query))
    running = "SELECT count() AS n FROM system.processes WHERE query_kind = 'Insert' AND query LIKE {start:String}"
    async with asyncio.timeout(10):
        while (await clickhouse.query(admin, running, {"start": f"INSERT INTO {into} %"}))[0]["n"] in (0, "0"):
            await asyncio.sleep(0.05)
    return task


def test_a_first_install_has_nothing_to_wait_for(database: str) -> None:
    async def check() -> int:
        clickhouse, admin = _connect()
        try:
            return await wait_for_inserts(clickhouse, admin)
        finally:
            await clickhouse.aclose()

    assert asyncio.run(check()) == 0


@pytest.mark.parametrize("cluster", [None, "default"])  # the server's own cluster of one node
def test_only_inserts_into_the_projection_tables_that_run_at_the_start_are_waited_for(
    database: str, cluster: str | None
) -> None:
    async def check() -> None:
        clickhouse, admin = _connect()
        try:
            await clickhouse.execute(admin, f"CREATE DATABASE {database}", in_database=False)
            for table in ("plan_edits_by_code", "of_another_worker"):
                await clickhouse.execute(admin, f"CREATE TABLE {table} (x UInt8) ENGINE = MergeTree ORDER BY x")

            other = await _insert(clickhouse, admin, "of_another_worker", 8)
            assert await wait_for_inserts(clickhouse, admin, cluster=cluster) == 0

            first = await _insert(clickhouse, admin, f"{database}.plan_edits_by_code", 3)
            with pytest.raises(InsertsStillRunning, match=r"^1 insert"):
                await wait_for_inserts(clickhouse, admin, cluster=cluster, seconds=0)
            waiting = asyncio.create_task(wait_for_inserts(clickhouse, admin, cluster=cluster))
            await asyncio.sleep(0.5)  # it has taken the first
            later = await _insert(clickhouse, admin, "plan_edits_by_code", 8)
            assert await waiting == 1
            async with asyncio.timeout(2):
                await first
            assert not later.done() and not other.done()  # it neither waited for them nor ended them
            await asyncio.gather(later, other)
        finally:
            await clickhouse.aclose()

    asyncio.run(check())
