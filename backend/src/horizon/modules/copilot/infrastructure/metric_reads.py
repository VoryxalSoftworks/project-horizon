"""A metric query in ClickHouse (issue #135, ADR-0013), but one about a plan, which the planning module reads (issue
#563). The SQL is put together from the fixed pieces below and the columns that the checked definitions name; codes,
days and ids travel as parameters, and no name of the request is in it. The tenant is kept twice: the store shows the
tenant's reader its own rows only, and every table is asked for the tenant of the caller's context."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from uuid import UUID

from horizon.core.clickhouse import ClickHouseError, Row, Serving, Value
from horizon.core.data_scope import Dimension as Hierarchy
from horizon.core.data_scope import newest_versions, own_part
from horizon.core.http.serving import query_serving
from horizon.core.tenancy import TenantContext
from horizon.modules.copilot.domain.errors import MetricQueryTooLarge
from horizon.modules.copilot.domain.model import PERIOD, Bucket, Chosen, Dimension, Source

# A whole run of 300,000 series × 104 weeks is 31 million; one that a plan is built on is read by series instead.
MAX_ROWS_READ = 50_000_000
_TOO_LARGE = frozenset({158, 241})  # TOO_MANY_ROWS, which comes before anything is read, and MEMORY_LIMIT_EXCEEDED
_OWN = "tenant_id = {tenant:UUID}"
_FROM = {
    Source.FORECAST: f"forecast WHERE {_OWN} AND run_id = {{data:UUID}}",
    Source.DEMAND: f"demand_history WHERE {_OWN} AND source IN "  # noqa: S608 - constants
    f"(SELECT source FROM snapshot_files WHERE {_OWN} AND snapshot_id = {{data:UUID}})",
    Source.STOCK: f"inventory_balances WHERE {_OWN} AND snapshot_id = {{data:UUID}}",
}
_START = {
    Bucket.WEEK: f"toMonday({PERIOD})",
    Bucket.MONTH: f"toStartOfMonth({PERIOD})",
    Bucket.QUARTER: f"toStartOfQuarter({PERIOD})",
}


def compiled(
    context: TenantContext, chosen: Chosen, data: UUID, own: Bucket | None, versions: Mapping[Hierarchy, UUID]
) -> tuple[str, dict[str, Value]]:
    """The query and its parameters: one row more than the limit, to tell whether there are more. `data` is the run or
    the snapshot, and `own` the length of its periods. `versions` are the hierarchies' that the caller's data scope
    is read by."""
    params: dict[str, Value] = {"tenant": context.tenant_id, "data": data, "limit": chosen.limit + 1}
    keys = [f"d{place}" for place in range(len(chosen.dimensions))]
    shown = [f"{_key(one, chosen.bucket, own)} AS {key}" for one, key in zip(chosen.dimensions, keys, strict=True)]
    shown += [f"sum({metric.column}) AS m{place}" for place, metric in enumerate(chosen.metrics)]
    where = _FROM[chosen.source]
    for place, (dimension, codes) in enumerate(chosen.filters):
        where += f" AND {dimension.column} IN {{f{place}:Array(String)}}"
        params[f"f{place}"] = codes
    if chosen.first is not None:
        where += f" AND {PERIOD} >= {{first:Date}}"
        params["first"] = chosen.first
    if chosen.last is not None:
        where += f" AND {PERIOD} <= {{last:Date}}"
        params["last"] = chosen.last
    for one in own_part(versions, params, stock=chosen.source is Source.STOCK):
        where += f" AND {one}"
    order = ([] if chosen.order_by is None else [f"m{chosen.order_by} DESC NULLS LAST"]) + keys
    sql = f"SELECT {', '.join(shown)} FROM {where}"  # noqa: S608 - fixed pieces and checked columns
    # A sum over nothing is a row with 0, which reads as a number of the data: no rows then, as with dimensions.
    sql += f" GROUP BY {', '.join(keys)}" if keys else " HAVING count() > 0"
    sql += f" ORDER BY {', '.join(order)}" if order else ""
    sql += f" LIMIT {{limit:UInt32}} SETTINGS max_rows_to_read = {MAX_ROWS_READ}, read_overflow_mode = 'throw'"
    return sql, params


def _key(dimension: Dimension, bucket: Bucket | None, own: Bucket | None) -> str:
    if dimension.column != PERIOD:
        return f"toString({dimension.column})"
    return f"toString({PERIOD if bucket is None or bucket is own else _START[bucket]})"


async def read(serving: Serving, context: TenantContext, chosen: Chosen, data: UUID, own: Bucket | None) -> list[Row]:
    sql, params = compiled(context, chosen, data, own, await newest_versions())
    with within_limits():
        return await query_serving(serving, context, sql, params)


@contextmanager
def within_limits() -> Iterator[None]:
    """A query that passes the limits of what one may read is the caller's to change."""
    try:
        yield
    except ClickHouseError as error:
        if error.code in _TOO_LARGE:
            raise MetricQueryTooLarge("ask for fewer periods, or for the numbers in parts") from error
        raise
