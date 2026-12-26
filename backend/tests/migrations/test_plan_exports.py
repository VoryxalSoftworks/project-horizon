"""Exports of a plan version (issue #314), through the API, the export worker and the lake: the plan of
`test_plan_grid.py`, whose every number is known, with the edits of `test_plan_adjustments.py`. Run `make up` first,
then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from functools import partial
from typing import Any

import httpx
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
import pytest
from sqlalchemy import text
from temporalio.worker import Worker
from test_forecast_exports import downloaded, link, xlsx_rows
from test_forecast_runs import HORIZON
from test_ingestion import grants
from test_plan_adjustments import Plan
from test_plan_grid import KEYS, WEEKS, Grid, build, series
from test_upload_routes import until

from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.domain import exports as domain
from horizon.modules.forecasting.workflows import export_activities
from horizon.modules.planning import api as planning
from horizon.modules.planning.application import export_rows
from horizon.modules.planning.application.export_rows import read_plan_rows
from horizon.modules.planning.domain import edits as rules

pytestmark = [pytest.mark.integration, pytest.mark.slow]

CODES = [*KEYS.values(), "demand_type"]
Rows = list[dict[str, Any]]
Run = Callable[[Callable[[Grid], Awaitable[None]]], None]


async def exporting(stack: Any, opened: AsyncExitStack[Any]) -> Grid:  # noqa: ANN401 - conftest's FileStack
    """The grid's plan, the API and a worker of the export queue."""
    g = await build(stack, opened)
    g.api.app.state.rate_limiter = None  # one caller makes every request of this file
    rows = partial(read_plan_rows, g.work, g.serving.clickhouse, g.serving.identities)
    activities = export_activities.ExportActivities(g.work, g.storage, rows)
    worker = Worker(
        await connect(load_settings()),
        task_queue=forecasting.EXPORT_TASK_QUEUE,
        workflows=list(forecasting.EXPORT_WORKFLOWS),
        activities=[activities.make, activities.finish],
        interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(g.work))],
    )
    await opened.enter_async_context(worker)
    return g


@pytest.fixture(scope="module")
def grid(file_stack: Any) -> Iterator[Run]:  # noqa: ANN401
    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(exporting(file_stack, opened))
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


async def requested(g: Grid, version: str, fmt: str, **options: Any) -> httpx.Response:  # noqa: ANN401
    return await g.ask("POST", f"/plan-versions/{version}/exports", json={"format": fmt}, **options)


async def finished(g: Grid, version: str, fmt: str) -> dict[str, Any]:
    response = await requested(g, version, fmt)
    assert response.status_code == 202, response.text
    export_id = response.json()["id"]
    assert response.headers["Location"] == f"/v1/exports/{export_id}"

    async def read() -> dict[str, Any]:
        found: dict[str, Any] = (await g.ask("GET", f"/exports/{export_id}")).json()
        return found

    return await until(read, lambda body: body["status"] != "queued")


async def file_of(g: Grid, version: str, fmt: str) -> Rows:
    exported = await finished(g, version, fmt)
    assert exported["status"] == "ready", exported
    body = await downloaded(g.api, g.acme, exported["id"])
    rows: Rows
    if fmt == "csv":
        rows = pacsv.read_csv(io.BytesIO(body)).to_pylist()
    elif fmt == "xlsx":
        rows = xlsx_rows(body)
    else:
        rows = pq.read_table(io.BytesIO(body)).to_pylist()
    assert exported["rows"] == len(rows)
    return [{name: None if value == "" else value for name, value in row.items()} for row in rows]


def expected(plan: Plan) -> Rows:
    """Every series and week with its numbers, made here."""
    rows = []
    for place, keys in enumerate(series()):
        for week, start in enumerate(WEEKS):
            codes = {KEYS[name]: code for name, code in keys.items()} | {"demand_type": None}
            statistical = float(place * 10 + week + 1)
            rows.append(
                {**codes, "period_start": start, "statistical": statistical, "consensus": plan.numbers[place][week]}
            )
    return sorted(rows, key=lambda row: (*(row[name] or "" for name in CODES), row["period_start"]))


def same(found: Rows, wanted: Rows) -> None:
    assert len(found) == len(wanted)
    for row, one in zip(found, wanted, strict=True):
        assert list(row) == list(one)
        assert {**row, "consensus": 0} == {**one, "consensus": 0}
        assert row["consensus"] == pytest.approx(one["consensus"], abs=1e-5)


def test_a_plan_export_has_the_grids_numbers_in_every_format(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        await plan.edit("scale", 1.7, ("product", 3, ["PR3-0"]), first=WEEKS[1].isoformat())
        wanted = expected(plan)
        for fmt in ("csv", "xlsx", "parquet"):
            same(await file_of(g, plan.id, fmt), wanted)
        exported = await finished(g, plan.id, "parquet")
        assert (exported["kind"], exported["plan_version_id"], exported["edits_seq"]) == ("plan", plan.id, 1)
        table = pq.read_table(io.BytesIO(await downloaded(g.api, g.acme, exported["id"])))
        assert table.schema.field("period_start").type == pa.date32()
        assert {table.schema.field(name).type for name in ("statistical", "consensus")} == {pa.float64()}
        totals = await plan.consensus("product", 1)
        for item, values in totals.items():
            mine = [
                sum(row["consensus"] for row in wanted if row["item_code"] == item and row["period_start"] == w)
                for w in WEEKS
            ]
            assert mine == pytest.approx(values, abs=1e-4)
        response = await link(g.api, g.acme, exported["id"])
        assert f"/exports/{exported['id']}/" in response.headers["Location"]
        assert "X-Amz-Expires=60" in response.headers["Location"]

    grid(scenario)


def test_an_export_has_the_edits_it_was_asked_with(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        same(await file_of(g, plan.id, "parquet"), expected(plan))  # none
        await plan.edit("scale", 2, ("location", 1, ["L1"]))
        await plan.edit("delta", 300, ("product", 8, ["PR8-0"]))
        before = expected(plan)
        first = await finished(g, plan.id, "parquet")
        await plan.edit("scale", 3)
        table = pq.read_table(io.BytesIO(await downloaded(g.api, g.acme, first["id"])))
        same(table.to_pylist(), before)
        # Made again after the later edit, by a worker that was late, the file is of the same edits.
        header, blocks, _ = await read_plan_rows(
            g.work, g.serving.clickhouse, g.serving.identities, g.acme, uuid.UUID(plan.id), first["edits_seq"]
        )
        late = await asyncio.to_thread(lambda: pa.concat_tables(blocks))
        assert late.column_names == header
        same(late.to_pylist(), before)

    grid(scenario)


def test_an_undo_and_a_fold_are_right_in_an_export(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "FOLD_ROWS", 1)

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        edit = await plan.edit("scale", 2, ("location", 1, ["L1"]))
        edited = expected(plan)
        first = await finished(g, plan.id, "parquet")
        await plan.edit("scale", 1.5, ("location", 1, ["L2"]))
        await plan.undo(edit)
        assert await plan.folds()
        same(await file_of(g, plan.id, "parquet"), expected(plan))
        # The file asked for before the undo, made after it and after the fold.
        _, blocks, _ = await read_plan_rows(
            g.work, g.serving.clickhouse, g.serving.identities, g.acme, uuid.UUID(plan.id), first["edits_seq"]
        )
        same((await asyncio.to_thread(lambda: pa.concat_tables(blocks))).to_pylist(), edited)

    grid(scenario)


def test_an_export_reads_the_last_fold_before_its_edits(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "FOLD_ROWS", 1)
    monkeypatch.setattr(export_rows, "BLOCK_ROWS", 7 * HORIZON)

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)

        async def at(seq: int) -> Rows:
            _, blocks, _ = await read_plan_rows(
                g.work, g.serving.clickhouse, g.serving.identities, g.acme, uuid.UUID(plan.id), seq
            )
            return (await asyncio.to_thread(lambda: pa.concat_tables(blocks))).to_pylist()

        wanted = [expected(plan)]
        for value, *where in ((2,), (1.5, ("product", 1, ["I3"])), (3,), (0.5, ("product", 1, ["I4"]))):
            await plan.edit("scale", value, *where)
            wanted.append(expected(plan))
        assert await plan.folds() == [1, 3]  # the edits of the whole plan
        for seq, rows in enumerate(wanted):
            same(await at(seq), rows)
        await plan.lose("plan_folds", "seq = 1")  # as a replay leaves it, which makes the last one again
        for seq in (1, 2):
            same(await at(seq), wanted[seq])
        # What the blocks do not read may go: the edits that are in the fold.
        await plan.lose("plan_edits", "seq <= 3")
        for seq in (3, 4):
            same(await at(seq), wanted[seq])

    grid(scenario)


def test_a_failed_edit_changes_nothing(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        where = ("product", 1, ["I3"])
        total = sum(sum(plan.numbers[row]) for row in {row for row, _ in plan.cells(where)})
        # Both are fine alone; after the first one, the second takes away more than there is.
        for _ in range(2):
            made = await plan.post("delta", -0.6 * total, where)
            assert made.status_code == 202, made.text
        await plan.apply()
        plan.expect("delta", -0.6 * total, where)
        exported = await finished(g, plan.id, "csv")
        assert exported["edits_seq"] == 2
        same(await file_of(g, plan.id, "csv"), expected(plan))

    grid(scenario)


def test_an_export_waits_for_pending_edits(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        assert (await plan.post("scale", 2)).status_code == 202
        refused = await requested(g, plan.id, "csv")
        assert (refused.status_code, refused.json()["code"]) == (409, "adjustments_pending")
        assert int(refused.headers["Retry-After"]) > 0
        await plan.apply()
        assert (await requested(g, plan.id, "csv")).status_code == 202

    grid(scenario)


def test_an_edit_makes_the_next_export_a_new_one(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        first = await finished(g, plan.id, "csv")
        assert (await requested(g, plan.id, "csv")).json()["id"] == first["id"]
        assert (await requested(g, plan.id, "parquet")).json()["id"] != first["id"]
        other = await Plan.new(g)  # on the same run
        assert (await requested(g, other.id, "csv")).json()["id"] != first["id"]
        await plan.edit("scale", 2)
        second = await finished(g, plan.id, "csv")
        assert (second["id"] != first["id"], second["edits_seq"]) == (True, 1)

    grid(scenario)


def test_the_blocks_hold_every_series_once(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(export_rows, "BLOCK_ROWS", 7 * HORIZON)  # the grid's lake parts cut series: some have two rows

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        await plan.edit("scale", 0.5, ("channel", 1, ["H1"]))
        _, blocks, rows = await read_plan_rows(
            g.work, g.serving.clickhouse, g.serving.identities, g.acme, uuid.UUID(plan.id), 1
        )
        made = await asyncio.to_thread(lambda: list(blocks))
        assert max(block.num_rows for block in made) == 7 * HORIZON
        assert rows == sum(block.num_rows for block in made) == len(series()) * HORIZON
        same(pa.concat_tables(made).to_pylist(), expected(plan))

    grid(scenario)


def test_codes_are_data_and_never_formulas(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    risky = "=HYPERLINK(1)"
    real = export_rows.block_of

    def renamed(*args: Any) -> pa.Table:  # noqa: ANN401
        table = real(*args)
        return table.set_column(0, "item_code", pa.array([risky] * table.num_rows, pa.string()))

    monkeypatch.setattr(export_rows, "block_of", renamed)

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        assert {row["item_code"] for row in await file_of(g, plan.id, "csv")} == {f"'{risky}"}
        for fmt in ("xlsx", "parquet"):  # a string cell, and a typed column
            assert {row["item_code"] for row in await file_of(g, plan.id, fmt)} == {risky}

    grid(scenario)


def test_an_xlsx_too_large_for_a_sheet_fails_and_says_why(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(domain, "XLSX_ROWS", 50)

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        failed = await finished(g, plan.id, "xlsx")
        assert (failed["status"], failed["error_code"]) == ("failed", "export_too_large")
        again = await requested(g, plan.id, "xlsx")
        assert (again.status_code, again.json()["code"]) == (422, "export_too_large")
        assert (await finished(g, plan.id, "csv"))["status"] == "ready"

    grid(scenario)


def test_another_tenant_finds_no_plan_and_no_export(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        exported = await finished(g, g.version, "csv")
        asked = await requested(g, g.version, "csv", tenant=g.other)
        read = await g.ask("GET", f"/exports/{exported['id']}", tenant=g.other)
        download = await g.ask("GET", f"/exports/{exported['id']}/download", tenant=g.other)
        unknown = await requested(g, str(uuid.uuid4()), "csv")
        assert (asked.status_code, asked.json()["code"]) == (404, "plan_version_not_found")
        assert (read.status_code, read.json()["code"]) == (404, "export_not_found")
        assert (download.status_code, download.json()["code"]) == (404, "export_not_found")
        assert unknown.status_code == 404
        # And the reader of another tenant finds none of the plan's rows.
        with pytest.raises(planning.PlanVersionNotFound):
            await read_plan_rows(g.work, g.serving.clickhouse, g.serving.identities, g.other, uuid.UUID(g.version), 0)

    grid(scenario)


def test_a_plan_export_expires_with_the_others(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        exported = await finished(g, plan.id, "csv")
        async with g.work.transaction(g.acme) as connection:  # a week later
            await connection.execute(
                text(
                    "UPDATE forecasting.exports SET created_at = created_at - interval '7 days',"
                    " finished_at = finished_at - interval '7 days', expires_at = expires_at - interval '7 days'"
                    " WHERE id = :id AND expires_at = created_at + interval '7 days'"
                ),
                {"id": exported["id"]},
            )
        expired = await link(g.api, g.acme, exported["id"])
        assert (expired.status_code, expired.json()["code"]) == (410, "export_expired")
        assert (await requested(g, plan.id, "csv")).json()["id"] != exported["id"]

    grid(scenario)


def test_each_step_of_a_plan_export_is_audited(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def events(g: Grid, export_id: str) -> dict[str, dict[str, Any]]:
        rows = await g.admin.fetch(
            "SELECT action, details FROM audit.events WHERE target_type = 'export' AND target_id = $1", export_id
        )
        return {row["action"]: json.loads(row["details"]) for row in rows}

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        exported = await finished(g, plan.id, "csv")
        await downloaded(g.api, g.acme, exported["id"])
        found = await events(g, exported["id"])
        assert set(found) == {"export.requested", "export.completed", "export.downloaded"}
        for action in ("export.requested", "export.downloaded"):
            assert (found[action]["plan_version_id"], found[action]["edits_seq"]) == (plan.id, 0)
            assert found[action]["kind"] == "plan"
        monkeypatch.setattr(domain, "XLSX_ROWS", 50)
        failed = await finished(g, plan.id, "xlsx")
        assert set(await events(g, failed["id"])) == {"export.requested", "export.failed"}

    grid(scenario)


def test_a_forecast_run_is_not_exported_as_a_plan(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        run_id = (await g.ask("GET", f"/plan-versions/{g.version}")).json()["run_id"]
        body = {"kind": "plan", "format": "csv"}
        assert (await g.ask("POST", f"/forecast-runs/{run_id}/exports", json=body)).status_code == 422

    grid(scenario)


def test_an_export_that_lacks_series_fails(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        run_id = (await g.ask("GET", f"/plan-versions/{plan.id}")).json()["run_id"]
        # The run was loaded with one series more than ClickHouse holds now.
        change = "UPDATE planning.grid_loads SET rows = rows + $1 WHERE target_id = $2"
        await g.admin.execute(change, 1, uuid.UUID(run_id))
        try:
            failed = await finished(g, plan.id, "csv")
        finally:
            await g.admin.execute(change, -1, uuid.UUID(run_id))
        assert (failed["status"], failed["error_code"]) == ("failed", "projection_mismatch")
        assert (await finished(g, plan.id, "csv"))["status"] == "ready"  # asking again makes it again

    grid(scenario)


def test_every_demand_type_is_in_the_file_and_none_is_added_up(grid: Run) -> None:
    async def scenario(g: Grid) -> None:  # the file's last: it publishes another run
        version = await g.plan(await g.run(demand_types=("order", "shipment")))
        waiting = await requested(g, version, "parquet")
        assert (waiting.status_code, waiting.json()["code"]) == (409, "grid_not_ready")  # and its load is asked for
        await g.load(version)
        rows = await file_of(g, version, "parquet")
        assert len(rows) == 2 * len(series()) * HORIZON
        for place, kind in enumerate(("order", "shipment")):
            total = sum(row["statistical"] for row in rows if row["demand_type"] == kind)
            assert total == sum(
                place * 1000 + one * 10 + lag for one in range(len(series())) for lag in range(1, HORIZON + 1)
            )

    grid(scenario)
