"""The ranges of the planning grid's rows (issue #418), through the API and from ClickHouse: the plan of
`test_plan_grid`, on a second run that also keeps errors written by hand. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack
from typing import Any

import httpx
import pyarrow as pa
import pytest
from test_forecast_runs import HORIZON, RUN_SETTINGS
from test_plan_grid import KEYS, TYPES, UNPLACED, WEEKS, Grid, at, build, node, series

from horizon.modules.forecasting.application.backtesting import ERRORS_SCHEMA

pytestmark = [pytest.mark.integration, pytest.mark.slow]

ERRORS = 20  # so the bounds are the 2nd lowest and the 2nd highest: k = floor(21 x 0.1)
NEW = "I7"  # an item whose series were never scored

type Keep = Callable[[dict[str, Any]], bool]
type Bounds = tuple[list[float], list[float]] | None


def missed(place: int, keys: dict[str, str]) -> list[float | None]:
    """The errors of a series: whole numbers, so their sums are exact in any order. A few are of one sign."""
    if keys["product"] == NEW:
        return [None] * ERRORS
    return [None if place % 11 == 1 and k < 5 else float((place * 7 + k * k) % 23 - 11) for k in range(ERRORS)]


def errors_table(demand_types: Sequence[str | None] = (None,)) -> pa.Table:
    """Those of the second type are of the next series, so the two differ."""
    rows = [
        {**{KEYS[name]: code for name, code in keys.items()}, "demand_type": of, "errors": missed(place + kind, keys)}
        for kind, of in enumerate(demand_types)
        for place, keys in enumerate(series())
    ]
    return pa.Table.from_pylist(rows, schema=ERRORS_SCHEMA)


@pytest.fixture(scope="module")
def grid(file_stack: Any) -> Iterator[Callable[[Callable[[Grid], Awaitable[None]]], None]]:  # noqa: ANN401
    """Runs a scenario on a plan version of the run with errors, built once for the file."""

    async def ready(opened: AsyncExitStack[Any]) -> Grid:
        g = await build(file_stack, opened)
        g.without_errors = g.version
        g.version = await g.plan(await g.run(errors_table()))
        await g.load(g.version)
        return g

    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(ready(opened))
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


Run = Callable[[Callable[[Grid], Awaitable[None]]], None]


async def ranges(g: Grid, rows: list[tuple[str, int]], version: str = "", **body: Any) -> httpx.Response:  # noqa: ANN401
    levels = [{"hierarchy": name, "level": level} for name, level in rows]
    path = f"/plan-versions/{version or g.version}/grid:ranges"
    return await g.ask("POST", path, json={"rows": levels, "limit": 200, **body})


def bounds(answer: httpx.Response) -> dict[str | None, Bounds]:
    assert answer.status_code == 200, answer.text
    assert answer.json()["unavailable"] is None
    return {row["code"]: row["low"] and (row["low"], row["high"]) for row in answer.json()["rows"]}


def expected(g: Grid, hierarchy: str, level: int, keep: Keep = lambda _: True) -> dict[str | None, Bounds]:
    """The ranges by node, made here from the errors of the node's series, origin by origin and week by week."""
    points = g.expected(hierarchy, level, keep)
    errors: dict[str | None, list[list[float | None]]] = {code: [] for code in points}
    for place, keys in enumerate(series()):
        codes = {KEYS[name]: code for name, code in keys.items()}
        if keep(codes):
            errors[node(hierarchy, keys[hierarchy], level)].append(missed(place, keys))
    found: dict[str | None, Bounds] = {}
    for code, values in points.items():
        assert len(errors[code]) > 1, "a row of one series has its own range"
        columns = [[one for one in column if one is not None] for column in zip(*errors[code], strict=True)]
        sums = sorted(sum(column) for column in columns if column)
        found[code] = ([max(v + sums[1], 0.0) for v in values], [v + sums[-2] for v in values]) if sums else None
    return found


def test_a_rows_range_comes_from_the_joint_errors_of_its_series(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        for hierarchy, level in (("product", 8), ("product", 2), ("location", 1), ("customer", 3), ("channel", 1)):
            answer = await ranges(g, [(hierarchy, level)])
            assert bounds(answer) == expected(g, hierarchy, level), (hierarchy, level)
            body = answer.json()
            assert body["levels"] == [0.1, 0.9]
            assert body["periods"] == [week.isoformat() for week in WEEKS]
            assert body["measured_periods"] == RUN_SETTINGS.backtest.horizon < HORIZON
            assert sum(row["series"] for row in body["rows"]) == len(series())
            unmeasured = sum(keys["product"] == NEW for keys in series())
            assert sum(row["measured_series"] for row in body["rows"]) == len(series()) - unmeasured

    grid(scenario)


def test_the_same_body_gives_the_ranges_of_the_same_rows(grid: Run) -> None:
    """Nested, filtered, by page and with the row outside the hierarchy."""

    async def scenario(g: Grid) -> None:
        filters = [{"hierarchy": "customer", "level": 1, "codes": ["C0"]}]
        for rows, body in (
            ([("product", 3), ("location", 1)], {"parents": ["PR3-0"], "filters": filters}),
            ([("product", 8), ("location", 2)], {"parents": [None]}),
            ([("product", 1)], {"filters": filters}),
        ):
            numbers = (await g.query(rows, **body)).json()
            found = (await ranges(g, rows, **body)).json()
            assert numbers["rows"], rows
            assert [(row["code"], row["series"]) for row in found["rows"]] == [
                (row["code"], row["series"]) for row in numbers["rows"]
            ]
            for row, shown in zip(found["rows"], numbers["rows"], strict=True):
                if row["low"] is not None:
                    assert all(low <= v for low, v in zip(row["low"], shown["values"], strict=True))

        keep = lambda row: at("product", 3, "PR3-0")(row) and row["customer_code"] == "C0"  # noqa: E731
        inside = await ranges(g, [("product", 3), ("location", 1)], parents=["PR3-0"], filters=filters)
        assert bounds(inside) == expected(g, "location", 1, keep)
        outside = await ranges(g, [("product", 8), ("location", 2)], parents=[None])
        assert bounds(outside) == expected(g, "location", 2, at("product", 1, UNPLACED))

        whole = (await ranges(g, [("product", 2)])).json()["rows"]
        assert whole[-1]["code"] is None
        numbers = (await g.query([("product", 2)], limit=3)).json()
        first = (await ranges(g, [("product", 2)], limit=3)).json()
        assert first["next_cursor"] == numbers["next_cursor"]  # so either one asks for the next page of both
        rest = (await ranges(g, [("product", 2)], limit=3, cursor=first["next_cursor"])).json()
        assert first["rows"] + rest["rows"] == whole and rest["next_cursor"] is None

        few = (await ranges(g, [("product", 8)], first=WEEKS[2].isoformat())).json()
        every = (await ranges(g, [("product", 8)])).json()
        assert few["measured_periods"] == every["measured_periods"] - 2
        assert [row["low"] for row in few["rows"]] == [row["low"][2:] for row in every["rows"]]

    grid(scenario)


def test_a_row_of_one_series_has_its_own_range(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        one = series()[8]
        filters = [
            {"hierarchy": name, "level": 1, "codes": [one[name]]} for name in ("location", "customer", "channel")
        ]
        answer = (await ranges(g, [("product", 1)], filters=filters, first=WEEKS[1].isoformat())).json()
        assert answer["rows"] and all(row["series"] == 1 for row in answer["rows"])
        for row in answer["rows"]:
            wanted = {**one, "product": row["code"]}
            own = [r for r in g.rows if all(r[KEYS[name]] == code for name, code in wanted.items())][1:]
            assert (row["low"], row["high"]) == ([r["p10"] for r in own], [r["p90"] for r in own])

    grid(scenario)


def test_a_row_of_new_items_has_no_range(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        rows = {row["code"]: row for row in (await ranges(g, [("product", 1)])).json()["rows"]}
        assert (rows[NEW]["low"], rows[NEW]["high"], rows[NEW]["measured_series"]) == (None, None, 0)
        assert rows[NEW]["series"] > 1 and rows["I6"]["low"] is not None

    grid(scenario)


def test_a_range_is_of_one_demand_type(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        version = await g.plan(await g.run(errors_table(TYPES), TYPES))
        await g.load(version)
        orders = await ranges(g, [("product", 8)], version, demand_type="order")
        assert orders.json()["demand_type"] == "order"
        assert bounds(orders) == expected(g, "product", 8)  # as the run that has no type and the same series
        shipments = await ranges(g, [("product", 8)], version, demand_type="shipment")
        points = (await g.query([("product", 8)], version, demand_type="shipment")).json()["rows"]
        for row, numbers, other in zip(shipments.json()["rows"], points, orders.json()["rows"], strict=True):
            assert all(low < v < high for low, v, high in zip(row["low"], numbers["values"], row["high"], strict=True))
            assert row["series"] == other["series"] and row["low"][0] > other["high"][0]
        for bucket in (None, "month"):
            unnamed = await ranges(g, [("product", 8)], version, bucket=bucket)
            assert (unnamed.status_code, unnamed.json()["code"]) == (422, "demand_type_required")

    grid(scenario)


def test_months_and_quarters_say_that_there_are_none(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        for bucket in ("month", "quarter"):
            answer = await ranges(g, [("product", 8)], bucket=bucket)
            assert answer.status_code == 200
            assert (answer.json()["unavailable"], answer.json()["rows"]) == ("weeks_only", [])
            assert (await g.query([("product", 8)], bucket=bucket)).json()["rows"]
        assert bounds(await ranges(g, [("product", 8)], bucket="week")) == expected(g, "product", 8)

    grid(scenario)


def test_a_plan_on_a_run_without_errors_is_told_so_and_shows_its_numbers(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        old = g.without_errors
        answer = await ranges(g, [("product", 8)], old)
        assert answer.status_code == 200
        assert (answer.json()["unavailable"], answer.json()["rows"]) == ("run_without_errors", [])
        assert (await g.query([("product", 8)], old)).json()["rows"]

    grid(scenario)


def test_ranges_are_refused_as_the_numbers_are(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        body = {"rows": [{"hierarchy": "product", "level": 1}]}
        hidden = await g.ask("POST", f"/plan-versions/{g.version}/grid:ranges", json=body, tenant=g.other)
        assert (hidden.status_code, hidden.json()["code"]) == (404, "plan_version_not_found")
        repeated = await ranges(g, [("product", 2), ("product", 2)])
        assert (repeated.status_code, repeated.json()["code"]) == (422, "invalid_grid_query")
        waiting = await ranges(g, [("product", 8)], await g.plan(await g.run(errors_table())))
        assert (waiting.status_code, waiting.json()["code"]) == (409, "grid_not_ready")

    grid(scenario)
