"""What the grid may be asked, its columns and its SQL, without a database (issue #414)."""

import asyncio
from datetime import date
from unittest.mock import Mock
from uuid import UUID

import pytest

import horizon.modules.planning.http.router as router
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.tenancy import TenantContext
from horizon.modules.planning.domain.errors import InvalidGridQuery
from horizon.modules.planning.domain.grid import Bucket, Filter, GridQuery, Hierarchy, Level, columns
from horizon.modules.planning.infrastructure.grid_reads import Run, compiled
from horizon.modules.planning.workflows import grid_load_starter

BRAND, SKU, REGION = Level(Hierarchy.PRODUCT, 3), Level(Hierarchy.PRODUCT, 1), Level(Hierarchy.LOCATION, 2)
RUN, VERSION = UUID(int=1), UUID(int=2)


def asked(
    rows: tuple[Level, ...] = (BRAND,),
    parents: tuple[str, ...] = (),
    filters: tuple[Filter, ...] = (),
    bucket: Bucket | None = None,
    first: date | None = None,
    last: date | None = None,
) -> GridQuery:
    return GridQuery(rows, parents, filters, bucket, first, last)


@pytest.mark.parametrize("rows", [(), (BRAND, BRAND), (SKU, BRAND), (SKU, REGION, BRAND)])
def test_the_levels_of_a_hierarchy_go_down(rows: tuple[Level, ...]) -> None:
    with pytest.raises(InvalidGridQuery):
        asked(rows)


def test_a_level_needs_the_plans_hierarchy_version() -> None:
    asked((SKU,)).check_levels({})  # every series names its members
    asked((BRAND,)).check_levels({Hierarchy.PRODUCT: 3})
    for counts in ({}, {Hierarchy.PRODUCT: 2}, {Hierarchy.LOCATION: 8}):
        with pytest.raises(InvalidGridQuery):
            asked((BRAND,)).check_levels(counts)
        with pytest.raises(InvalidGridQuery):
            asked((SKU,), filters=(Filter(BRAND, ("x",)),)).check_levels(counts)


def test_the_columns_of_a_year_of_weeks() -> None:
    weeks = columns(asked(), date(2026, 12, 21), 4, Bucket.WEEK)
    assert weeks.starts == (date(2026, 12, 21), date(2026, 12, 28), date(2027, 1, 4), date(2027, 1, 11))
    months = columns(asked(bucket=Bucket.MONTH), date(2026, 12, 21), 4, Bucket.WEEK)
    assert (months.starts, months.of([1, 2, 4, 8])) == ((date(2026, 12, 1), date(2027, 1, 1)), [3, 12])
    quarters = columns(asked(bucket=Bucket.QUARTER), date(2026, 11, 1), 4, Bucket.MONTH)
    assert (quarters.starts, quarters.of([1, 2, 4, 8])) == ((date(2026, 10, 1), date(2027, 1, 1)), [3, 12])
    days = columns(asked(bucket=Bucket.WEEK), date(2026, 12, 23), 7, Bucket.DAY)
    assert (days.starts, days.of([1] * 7)) == ((date(2026, 12, 21), date(2026, 12, 28)), [5, 2])


def test_too_many_columns_or_a_finer_one_than_the_forecast_is_refused() -> None:
    with pytest.raises(InvalidGridQuery):
        columns(asked(), date(2026, 1, 1), 105, Bucket.DAY)
    with pytest.raises(InvalidGridQuery):
        columns(asked(bucket=Bucket.WEEK), date(2026, 1, 1), 3, Bucket.MONTH)
    assert len(columns(asked(last=date(2026, 1, 9)), date(2026, 1, 1), 105, Bucket.DAY).starts) == 9


def test_a_window_is_cut_before_the_sum() -> None:
    window = asked(bucket=Bucket.MONTH, first=date(2027, 1, 4), last=date(2027, 2, 1))
    shown = columns(window, date(2026, 12, 21), 20, Bucket.WEEK)
    assert (shown.skipped, shown.length) == (2, 5)
    assert (shown.starts, shown.of([1, 2, 4, 8, 16])) == ((date(2027, 1, 1), date(2027, 2, 1)), [15, 16])
    nothing = columns(asked(first=date(2030, 1, 1)), date(2026, 12, 21), 20, Bucket.WEEK)
    assert (nothing.length, nothing.starts, nothing.of([])) == (0, (), [])


def test_codes_must_fit_the_request_to_clickhouse() -> None:
    asked(filters=(Filter(SKU, tuple("A" * 64 for _ in range(200))),))
    for codes in (("\u00e7" * 64,) * 200, ("A" * 64,) * 500):
        with pytest.raises(InvalidGridQuery):
            asked(filters=(Filter(SKU, codes),))


def test_a_plan_is_made_whatever_happens_to_the_start_of_its_load(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_: object) -> None:
        raise RuntimeError("the key service refused")

    monkeypatch.setattr(router, "start_grid_load", fails)
    asyncio.run(router._prepare_grid(None, TenantContext(RUN), VERSION))


def test_a_start_that_does_not_answer_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: object, **__: object) -> None:
        await asyncio.sleep(60)

    assert grid_load_starter.START_SECONDS == 2  # integration tests wait longer (tests/conftest.py), a request does not
    monkeypatch.setattr(grid_load_starter, "start_tenant_workflow", never)
    monkeypatch.setattr(grid_load_starter, "START_SECONDS", 0.01)
    with pytest.raises(WorkflowsUnavailable):
        asyncio.run(grid_load_starter.start_grid_load(Mock(), TenantContext(RUN), VERSION))


def test_what_the_caller_sends_is_never_in_the_sql() -> None:
    text = "x') OR 1=1 --"
    query = asked((BRAND, REGION), (text,), (Filter(SKU, (text,)), Filter(REGION, (text,))))
    versions = {Hierarchy.PRODUCT: VERSION, Hierarchy.LOCATION: VERSION}
    sql, params = compiled(
        query,
        Run(RUN, "forecast_series_by_code", True),
        versions,
        after=text,
        limit=10,
        shown=columns(query, date(2026, 1, 5), 4, Bucket.WEEK),
    )
    assert text not in sql
    assert [value for value in params.values() if value in (text, (text,))] == [(text,), (text,), (text,), text]
