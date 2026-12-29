"""A question about a plan's numbers in ClickHouse (issue #563, 02-data-platform §4.3). The SQL is put together from the
fixed pieces below; codes, days, ids and levels travel as parameters.

It reads what the grid reads: one row per series with its periods in an array, the edits since the last fold and that
fold, and the members of the hierarchies it needs. The arrays are added first, and cut into periods after that, so the
numbers are added and rounded in the order the grid does it."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from uuid import UUID

from horizon.core.clickhouse import Serving, Value
from horizon.core.clickhouse_loads import COLUMNS
from horizon.core.data_scope import own_part
from horizon.core.http.serving import query_serving
from horizon.core.ranges import DECIMALS
from horizon.core.tenancy import TenantContext
from horizon.modules.planning.domain.grid import Columns, Hierarchy, Level
from horizon.modules.planning.domain.plan_metrics import AnswerRow, Key, Measure, Question
from horizon.modules.planning.infrastructure.grid_reads import Applied, Run, added_parts, condition
from horizon.modules.planning.infrastructure.lock_reads import MEMBER

_NONE = "emptyArrayFloat64()"


def compiled(
    context: TenantContext,
    question: Question,
    run: Run,
    versions: Mapping[Hierarchy, UUID],
    applied: Applied | None,
    shown: Columns,
) -> tuple[str, dict[str, Value]]:
    """The query and its parameters. `applied`: the plan's edits; None for a run's own forecast."""
    params: dict[str, Value] = {"tenant": context.tenant_id, "run": run.id, "limit": question.limit}
    where = ["tenant_id = {tenant:UUID}"]
    if question.demand_types is not None:
        where.append("demand_type IN {demand_types:Array(String)}")
        params["demand_types"] = question.demand_types
    where += [condition(one, versions, f"f{place}", params) for place, one in enumerate(question.filters)]
    where += own_part(versions, params)
    passed = " AND ".join(where)
    parts = [
        f"SELECT {COLUMNS}, forecast, {_NONE} AS added FROM {run.forecast_table} "  # noqa: S608 - fixed pieces
        f"WHERE run_id = {{run:UUID}} AND {passed}"
    ]
    if applied is not None and applied.progress.seq and Measure.CONSENSUS in question.measures:
        parts += [
            f"SELECT {COLUMNS}, {_NONE} AS forecast, added FROM {table} WHERE {of} AND {passed}"  # noqa: S608
            for table, of in added_parts(applied, params)
        ]
    joins, keys = _keys(question, versions, params)
    grouped = [f"{key} AS k{place}" for place, key in keys.items()]
    by_series = (
        f"SELECT {', '.join([*grouped, 'sumForEach(forecast) AS f', 'sumForEach(added) AS a'])} "  # noqa: S608
        f"FROM ({' UNION ALL '.join(parts)}) AS series{joins} "
        # A sum over nothing is a row, which would read as a number of the data.
        + (f"GROUP BY {', '.join(f'k{place}' for place in keys)}" if keys else "HAVING count() > 0")
    )
    columns = [f"k{place}" for place in keys]
    columns += [
        f"f AS {Measure.STATISTICAL.value}",
        # As long as the forecast also where there are no edits: both sides of an `if` may be worked out for every row.
        f"if(empty(a), f, arrayMap((one, more) -> round(one + more, {DECIMALS}), f, arrayResize(a, length(f)))) "
        f"AS {Measure.CONSENSUS.value}",
    ]
    lengths = [len(places) for places in shown.parts]
    if Key.PERIOD in question.by:
        params["starts"] = [start.isoformat() for start in shown.starts]
    else:
        lengths = [sum(lengths)]
    params |= {
        "places": list(range(1, len(lengths) + 1)),
        "lengths": lengths,
        "offsets": [1 + shown.skipped + sum(lengths[:place]) for place in range(len(lengths))],
    }
    codes = [
        f"{{starts:Array(String)}}[place] AS d{place}" if one is Key.PERIOD else f"toString(k{place}) AS d{place}"
        for place, one in enumerate(question.by)
    ]
    cut = "{offsets:Array(UInt32)}[place], {lengths:Array(UInt32)}[place]"
    values = [f"arraySum(arraySlice({one.value}, {cut})) AS m{place}" for place, one in enumerate(question.measures)]
    order = [] if question.order_by is None else [f"m{question.order_by} DESC"]
    # In a plan those under no node come last, as in the grid. A run's forecast has the order of its rows by period.
    order += [
        f"d{place}" if one is Key.PERIOD or applied is None else f"d{place} = '', d{place}"
        for place, one in enumerate(question.by)
    ]
    sql = (
        f"SELECT {', '.join([*codes, *values])} FROM (SELECT {', '.join(columns)} FROM ({by_series})) "  # noqa: S608
        f"ARRAY JOIN {{places:Array(UInt32)}} AS place{f' ORDER BY {", ".join(order)}' if order else ''} "
        f"LIMIT {{limit:UInt32}} SETTINGS max_rows_to_read = {int(question.max_rows_read)}, "
        "read_overflow_mode = 'throw'"
    )
    return sql, params


def _keys(
    question: Question, versions: Mapping[Hierarchy, UUID], params: dict[str, Value]
) -> tuple[str, dict[int, str]]:
    """The joins that the levels asked for need, one for each hierarchy, and what each place of `by` groups the series
    by; a period is no key of a series."""
    keys: dict[int, str] = {}
    nodes: dict[Hierarchy, list[str]] = defaultdict(list)
    for place, one in enumerate(question.by):
        if isinstance(one, Level) and one.level > 1:
            params[f"level{place}"] = one.level - 1
            nodes[one.hierarchy].append(f"nodes[{{level{place}:UInt8}}] AS node{place}")
            keys[place] = f"node{place}"  # empty for a member that the version does not have
        elif isinstance(one, Level):
            keys[place] = MEMBER[one.hierarchy]
        elif one is Key.DEMAND_TYPE:
            keys[place] = "demand_type"
    joins = ""
    for hierarchy, chosen in nodes.items():
        name = f"{hierarchy.value}_nodes"
        params[f"{name}_version"] = versions[hierarchy]
        joins += (
            f" ANY LEFT JOIN (SELECT member_code AS {name}_member, {', '.join(chosen)} FROM hierarchy_members "  # noqa: S608
            f"WHERE tenant_id = {{tenant:UUID}} AND hierarchy_version_id = {{{name}_version:UUID}}) AS {name} "
            f"ON {name}_member = {MEMBER[hierarchy]}"
        )
    return joins, keys


async def read(
    serving: Serving,
    context: TenantContext,
    question: Question,
    run: Run,
    versions: Mapping[Hierarchy, UUID],
    applied: Applied | None,
    shown: Columns,
) -> tuple[AnswerRow, ...]:
    if not shown.length:
        return ()
    sql, params = compiled(context, question, run, versions, applied, shown)
    return tuple(
        AnswerRow(
            tuple(str(row[f"d{place}"]) or None for place in range(len(question.by))),
            tuple(float(str(row[f"m{place}"])) for place in range(len(question.measures))),
        )
        for row in await query_serving(serving, context, sql, params)
    )
