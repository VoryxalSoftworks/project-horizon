"""The grid's tables ordered by the codes of the series (issue #476), next to those ordered by a hash: the same answers
from both, what a query reads, and runs and edits that are in the one or the other. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from typing import Any

import pyarrow as pa
import pytest
from alembic import command
from local_database import connect_as
from sqlalchemy.exc import DBAPIError
from test_forecast_runs import HORIZON
from test_grid_ranges import errors_table
from test_migrations import alembic_config
from test_plan_adjustments import Plan
from test_plan_exports import expected, same
from test_plan_grid import KEYS, LEVELS, TYPES, WEEKS, Grid, build, series, shown

from horizon.core.clickhouse import ClickHouseError, provision_tenant
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.db_roles import ADMIN
from horizon.modules.planning.application.export_rows import read_plan_rows
from horizon.modules.planning.domain import edits as rules

pytestmark = [pytest.mark.integration, pytest.mark.slow]

Run = Callable[[Callable[[Grid], Awaitable[None]]], None]
TABLES = ("forecast_series", "forecast_errors", "plan_edits", "plan_folds")
ITEMS, EACH = 4_000, 20  # of the large run: ten index granules of 8,192 rows
LARGE = ITEMS * EACH


@pytest.fixture(scope="module")
def grid(file_stack: Any) -> Iterator[Run]:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as patched, asyncio.Runner() as runner:
        for limit in ("USER", "TENANT"):  # the comparison asks more than a person does
            patched.setenv(f"HORIZON_RATE_LIMIT_{limit}_PER_MINUTE", "1000000")
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(build(file_stack, opened))
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


async def planned(g: Grid) -> Plan:
    """A plan on a run of its own, loaded: another test may have replaced the published one."""
    g.version = await g.plan(await g.run())
    await g.load(g.version)
    return await Plan.new(g)


async def count(g: Grid, table: str, where: str = "1", **params: Any) -> int:  # noqa: ANN401
    return await g.serving.count(g.acme.tenant_id, f"SELECT count() AS n FROM {table} WHERE {where}", params)  # noqa: S608


async def pages(g: Grid, version: str, route: str, body: dict[str, Any], limit: int) -> list[Any]:
    """Every row of the query, page after page, with its numbers rounded: the order of a sum moves its last bits."""
    rows: list[Any] = []
    cursor = None
    while True:
        asked = {**body, "limit": limit, "cursor": cursor}
        answer = await g.ask("POST", f"/plan-versions/{version}/grid:{route}", json=asked)
        assert answer.status_code == 200, answer.text
        found = answer.json()
        assert len(found["rows"]) <= limit
        rows += [rounded(row) for row in found["rows"]]
        cursor = found["next_cursor"]
        if cursor is None:
            return rows


def rounded(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, dict):
        return {key: rounded(one) for key, one in value.items()}
    if isinstance(value, list):
        return [rounded(one) for one in value]
    return round(value, 5) if isinstance(value, float) else value


def bodies() -> list[dict[str, Any]]:
    every_level = [{"rows": [{"hierarchy": name, "level": level}]} for name in KEYS for level in range(1, LEVELS + 1)]
    sku = [{"hierarchy": "product", "level": 1}]

    def only(*filters: tuple[str, int, list[str]]) -> list[dict[str, Any]]:
        return [{"hierarchy": name, "level": level, "codes": codes} for name, level, codes in filters]

    filtered = [
        only(("product", 1, ["I0", "I3", "NO"])),
        only(("product", 3, ["PR3-0"])),
        only(("location", 1, ["L2"])),
        only(("customer", 2, ["CU2-0"])),
        only(("channel", 1, ["H1"])),
        only(("product", 2, ["PR2-1"]), ("location", 1, ["L0"]), ("customer", 1, ["C1"]), ("channel", 1, ["H0"])),
    ]
    opened = [
        {"rows": [{"hierarchy": "product", "level": 3}, {"hierarchy": name, "level": 1}], "parents": ["PR3-1"]}
        for name in ("location", "customer", "channel", "product")
    ]
    outside = {"rows": [{"hierarchy": "product", "level": 2}, *sku], "parents": [None]}  # items in no node
    return [*every_level, *({"rows": sku, "filters": one} for one in filtered), *opened, outside]


def test_both_orders_answer_the_same(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "FOLD_ROWS", len(series()))  # so that a plan has a fold and later edits

    async def scenario(g: Grid) -> None:
        for types in ((None,), TYPES):
            versions = []
            for by_code in (False, True):
                monkeypatch.setattr(g.serving.clickhouse, "by_code", by_code)
                run_id = await g.run(errors_table(types), types)
                version = await g.plan(run_id)
                await g.load(version)
                plan = Plan(g, version)
                more: dict[str, Any] = {} if types == (None,) else {"demand_type": "order"}
                for operation, value, *scope in (
                    ("scale", 1.7),
                    ("scale", 1.1),
                    ("delta", 90, ("product", 1, ["I2"])),
                    ("set_total", 5000, ("location", 1, ["L1"])),
                ):
                    made = await plan.post(operation, value, *scope, **more)
                    assert made.status_code == 202, made.text
                    await plan.apply()
                assert await plan.folds()
                suffix = "_by_code" if by_code else ""
                for table in TABLES:
                    of = "run_id" if table.startswith("forecast") else "plan_version_id"
                    id_ = run_id if table.startswith("forecast") else uuid.UUID(version)
                    where = f"{of} = {{id:UUID}}"
                    held = [await count(g, f"{table}{one}", where, id=id_) for one in (suffix, "", "_by_code")]
                    assert held[0] and sum(held[1:]) == held[0], (table, by_code)
                versions.append(version)
            for body in bodies() if types == (None,) else bodies()[-11:]:  # filters and opened rows
                asked = body | more
                for route in ("query", "ranges"):
                    old, new = await asyncio.gather(*(pages(g, version, route, asked, 4) for version in versions))
                    assert old == new, (route, asked)

    grid(scenario)


async def reads(g: Grid, of: str) -> int:
    """The rows that the last query summing `of` read, as ClickHouse counted them."""
    s = g.serving
    await s.clickhouse.execute(s.admin, "SYSTEM FLUSH LOGS query_log")
    (last,) = await s.clickhouse.query(
        s.admin,
        "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' AND current_database = {db:String} "
        "AND query LIKE {like:String} AND query NOT LIKE '%query_log%' ORDER BY event_time_microseconds DESC LIMIT 1",
        {"db": s.clickhouse.database, "like": f"%sumForEach({of})%GROUP BY code%"},
    )
    return int(str(last["read_rows"]))


async def large(g: Grid) -> str:
    """A plan on a run of 80,000 series in ClickHouse, with one edit of all of them: the items `S…`, which no
    hierarchy has, and those of the tree."""
    s = g.serving
    run_id = await g.run()
    version = await g.plan(run_id)
    batch = await s.identities.batch(g.acme.tenant_id)
    keys = (
        "toUUID(getSetting('SQL_tenant_id')), {run:UUID}, toDate('2026-01-01'), 'test', cityHash64(number), "
        f"if(number % {ITEMS} < 8, concat('I', toString(number % {ITEMS})), "
        f"concat('S', leftPad(toString(number % {ITEMS}), 5, '0'))), "
        f"concat('L', toString(intDiv(number, {ITEMS}))), 'C0', 'H0', ''"
    )
    for into in (
        f"forecast_series_by_code SELECT {keys}, 1, toDate('{WEEKS[0]}'), {HORIZON}, "
        f"arrayWithConstant({HORIZON}, toFloat64(number + 1))",
        f"forecast_errors_by_code SELECT {keys}, arrayWithConstant({HORIZON}, toFloat32(1))",
    ):
        await s.clickhouse.execute(batch, f"INSERT INTO {into} FROM numbers({LARGE})", {"run": run_id})
    await g.admin.execute(
        "INSERT INTO planning.grid_loads (tenant_id, kind, target_id, rows, first_period, periods, bucket, "
        "demand_types, by_code) VALUES ($1, 'run', $2, $3, $4, $5, 'week', '{}', true)",
        g.acme.tenant_id,
        run_id,
        LARGE,
        WEEKS[0],
        HORIZON,
    )
    plan = Plan(g, version)
    assert (await plan.post("scale", 2)).status_code == 202
    await plan.apply()
    assert await count(g, "plan_edits_by_code", "plan_version_id = {v:UUID}", v=uuid.UUID(version)) == LARGE
    for table in TABLES[:3]:  # a query reads some of every data part, and how many there are is a matter of time
        await s.clickhouse.execute(s.admin, f"OPTIMIZE TABLE {table}_by_code FINAL")
    return version


def test_a_page_of_skus_reads_a_part_of_the_run(grid: Run) -> None:
    """And so does a query inside a product node: of the numbers, of the edits and of the ranges."""

    async def scenario(g: Grid) -> None:
        version = await large(g)
        inside = {"filters": [{"hierarchy": "product", "level": 2, "codes": ["PR2-0"]}]}
        for level, more in ((("product", 1), {}), (("location", 1), inside), (("product", 1), inside)):
            body = {"rows": [{"hierarchy": level[0], "level": level[1]}], "limit": 50, **more}
            first = (await g.query([level], version, **{**more, "limit": 50})).json()
            asked = [body] if first["next_cursor"] is None else [body, {**body, "cursor": first["next_cursor"]}]
            for one in asked:
                numbers = await g.ask("POST", f"/plan-versions/{version}/grid:query", json=one)
                assert numbers.json()["rows"] and numbers.json()["seq"] == 1
                for row in numbers.json()["rows"]:
                    assert row["series"] > 0 and row["consensus"] == [2 * value for value in row["values"]]
                ranges = await g.ask("POST", f"/plan-versions/{version}/grid:ranges", json=one)
                assert ranges.status_code == 200 and len(ranges.json()["rows"]) == len(numbers.json()["rows"])
                for of in ("forecast", "added", "errors"):
                    assert await reads(g, of) <= LARGE / 2, (of, one)
        await g.query([("product", 8)], version)  # what the limit above is a part of
        assert await reads(g, "forecast") >= LARGE

    grid(scenario)


def test_a_run_loaded_before_answers_while_and_after_it_moves(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        async def where_it_is() -> tuple[bool, int, int]:
            by_code = await g.admin.fetchval(
                "SELECT by_code FROM planning.grid_loads WHERE kind = 'run' AND target_id = $1", run_id
            )
            of_run = "run_id = {r:UUID}"
            old, new = [await count(g, f"forecast_series{one}", of_run, r=run_id) for one in ("", "_by_code")]
            return by_code, old, new

        clickhouse = g.serving.clickhouse
        monkeypatch.setattr(clickhouse, "by_code", False)
        run_id = await g.run()
        before = await g.plan(run_id)
        await g.load(before)
        rows = (await where_it_is())[1]
        monkeypatch.setattr(clickhouse, "by_code", True)
        assert await where_it_is() == (False, rows, 0) and rows

        async def right(version: str) -> None:
            for name, level in (("product", 1), ("product", 8), ("location", 2)):
                assert shown(await g.query([(name, level)], version)) == g.expected(name, level)

        await right(before)
        after = await g.plan(run_id)
        await right(after)  # the run is there, so a new plan on it need not wait

        # The load stops after its rows are sent and before it is recorded: they are read where they were.
        real = clickhouse.query

        async def stopped(who: Any, sql: str, params: Any = None) -> Any:  # noqa: ANN401
            if "groupUniqArray" in sql:
                raise ProjectionMismatch("a test")
            return await real(who, sql, params)

        monkeypatch.setattr(clickhouse, "query", stopped)
        with pytest.raises(ProjectionMismatch):
            await g.load(after)
        monkeypatch.setattr(clickhouse, "query", real)
        assert await where_it_is() == (False, rows, rows)
        await right(before)

        for _ in range(2):  # a repeat sends nothing
            await g.load(after)
            assert await where_it_is() == (True, rows, rows)
            await right(before)
            await right(after)
        monkeypatch.setattr(clickhouse, "by_code", False)  # and nothing moves back
        await g.load(after)
        assert await where_it_is() == (True, rows, rows)
        await right(after)

    grid(scenario)


def test_edits_in_both_tables_add_up(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    """A plan edited before the change goes on after it: a number, an undo, a repeat and a fold take both tables."""
    monkeypatch.setattr(rules, "FOLD_ROWS", 2 * len(series()))

    async def scenario(g: Grid) -> None:
        async def held(table: str) -> tuple[int, int]:
            of = "plan_version_id = {v:UUID}"
            old, new = [await count(g, f"{table}{one}", of, v=uuid.UUID(plan.id)) for one in ("", "_by_code")]
            return old, new

        clickhouse = g.serving.clickhouse
        monkeypatch.setattr(clickhouse, "by_code", False)
        plan, item = await planned(g), ("product", 1, ["I0"])
        first = await plan.edit("scale", 2)
        old = (await held("plan_edits"))[0]
        monkeypatch.setattr(clickhouse, "by_code", True)
        await plan.edit("delta", 70, ("location", 1, ["L1"]))
        await plan.check()
        assert (await held("plan_edits"))[0] == old and (await held("plan_edits"))[1]

        # As after a worker that stopped before it recorded the first edit: its rows are found in the old table.
        kept = await held("plan_edits")
        await plan.replay()
        assert await held("plan_edits") == kept

        await plan.edit("scale", 1.5)
        assert await plan.folds() == [3] and await held("plan_folds") == (0, first["series"])
        await plan.undo(await plan.edit("scale", 3, item))
        await plan.check()

        # An export reads the same: the run in the old order, the edits in both.
        _, blocks, _ = await read_plan_rows(g.work, clickhouse, g.serving.identities, g.acme, uuid.UUID(plan.id), 5)
        made = await asyncio.to_thread(lambda: list(blocks))
        same(pa.concat_tables(made).to_pylist(), expected(plan))

    grid(scenario)


def test_another_tenant_reads_and_writes_none_of_it(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("scale", 2)
        s = g.serving
        await provision_tenant(s.clickhouse, s.admin, s.identities, g.other.tenant_id)
        other_reader, other_batch = (
            await s.identities.reader(g.other.tenant_id),
            await s.identities.batch(g.other.tenant_id),
        )
        assert await count(g, "plan_edits_all") and await count(g, "forecast_series_by_code")
        for table in (*(f"{name}_by_code" for name in TABLES), *(f"{name}_all" for name in TABLES[1:])):
            (row,) = await s.clickhouse.query(other_reader, f"SELECT count() AS n FROM {table}")  # noqa: S608
            assert int(str(row["n"])) == 0, table
        for table in TABLES:
            with pytest.raises(ClickHouseError) as refused:
                await s.clickhouse.execute(
                    other_batch,
                    f"INSERT INTO {table}_by_code (tenant_id) VALUES ({{tenant:UUID}})",  # noqa: S608
                    {"tenant": g.acme.tenant_id},
                )
            assert refused.value.code == 469, table  # VIOLATED_CONSTRAINT

    grid(scenario)


def test_a_downgrade_stops_while_a_run_is_by_code(migrated: str) -> None:
    """The version before would find the run loaded, and read no rows of it."""

    async def loaded(by_code: bool) -> None:
        admin = await connect_as(ADMIN, migrated)
        try:
            await admin.execute("SET session_replication_role = replica")  # no tenant, for a row that is alone
            await admin.execute(
                "INSERT INTO planning.grid_loads (tenant_id, kind, target_id, rows, first_period, periods, bucket, "
                "demand_types, by_code) "
                "VALUES (gen_random_uuid(), 'run', gen_random_uuid(), 1, $1, 1, 'week', '{}', $2)",
                WEEKS[0],
                by_code,
            )
        finally:
            await admin.close()

    before = "c5a8e1f4d729"
    asyncio.run(loaded(False))  # one in the old table does not stop it
    command.downgrade(alembic_config(), before)
    command.upgrade(alembic_config(), "head")
    asyncio.run(loaded(True))
    with pytest.raises(DBAPIError, match="grid_loads_downgrade_check"):
        command.downgrade(alembic_config(), before)
