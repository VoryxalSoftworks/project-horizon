"""What the grid may be asked, its columns and its SQL, without a database (issue #414)."""

from datetime import date
from uuid import UUID

import pytest

from horizon.modules.planning.domain.errors import InvalidGridQuery
from horizon.modules.planning.domain.grid import Bucket, Filter, GridQuery, Hierarchy, Level, columns
from horizon.modules.planning.infrastructure.grid_reads import compiled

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


def test_what_the_caller_sends_is_never_in_the_sql() -> None:
    text = "x') OR 1=1 --"
    query = asked((BRAND, REGION), (text,), (Filter(SKU, (text,)), Filter(REGION, (text,))))
    versions = {Hierarchy.PRODUCT: VERSION, Hierarchy.LOCATION: VERSION}
    sql, params = compiled(query, RUN, versions, after=text, limit=10)
    assert text not in sql
    assert [value for value in params.values() if value in (text, (text,))] == [(text,), (text,), (text,), text]
