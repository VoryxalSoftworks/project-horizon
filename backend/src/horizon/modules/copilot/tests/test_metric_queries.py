"""What a metric query may ask, its SQL and who gets an answer, without a database (issue #135)."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, cast

import pytest

from horizon.core.clickhouse import ClickHouseError, Serving
from horizon.core.http.errors import Forbidden, ServingBusy
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.copilot.application.metrics import Answer, query_metrics
from horizon.modules.copilot.domain.errors import InvalidMetricQuery, MetricQueryTooLarge
from horizon.modules.copilot.domain.model import (
    Bucket,
    CodeFilter,
    MetricQuery,
    SemanticModel,
    SemanticModels,
    check_series,
    choose,
)
from horizon.modules.copilot.infrastructure.definitions import load_models
from horizon.modules.copilot.infrastructure.metric_reads import compiled

MODELS = load_models()
ACME = TenantContext(uuid.UUID(int=7))
RUN, SNAPSHOT, BALANCES = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)
JANUARY, JUNE = date(2026, 1, 1), date(2026, 6, 30)
READER = frozenset({Permission.DATA_READ})
SETTINGS = "LIMIT {limit:UInt32} SETTINGS max_rows_to_read = 50000000, read_overflow_mode = 'throw'"
OF_TENANT = "tenant_id = {tenant:UUID}"
OF_SNAPSHOT = f"source IN (SELECT source FROM snapshot_files WHERE {OF_TENANT} AND snapshot_id = {{data:UUID}})"  # noqa: S608, E501
DEMAND = f"FROM demand_history WHERE {OF_TENANT} AND {OF_SNAPSHOT} "
IN_PERIOD = "AND period_start >= {first:Date} AND period_start <= {last:Date} "
SOMETHING = "HAVING count() > 0 "
FORECAST = f"FROM forecast WHERE {OF_TENANT} AND run_id = {{data:UUID}} "
STOCK = f"FROM inventory_balances WHERE {OF_TENANT} AND snapshot_id = {{data:UUID}} "


def asked(*metrics: str, **rest: Any) -> MetricQuery:  # noqa: ANN401 - the query's own fields
    return MetricQuery(1, metrics, **rest)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (asked("forecast_quantity"), f"SELECT sum(forecast) AS m0 {FORECAST}{SOMETHING}"),
        (
            asked("demand_quantity", "demand_value", first=JANUARY, last=JUNE),
            f"SELECT sum(quantity) AS m0, sum(value) AS m1 {DEMAND}{IN_PERIOD}{SOMETHING}",
        ),
        (
            asked("stock_on_hand", "stock_in_transit", "stock_on_order"),
            f"SELECT sum(on_hand) AS m0, sum(in_transit) AS m1, sum(on_order) AS m2 {STOCK}{SOMETHING}",
        ),
        (
            asked(
                "forecast_quantity",
                dimensions=("item", "period"),
                filters=(CodeFilter("location", ("L1", "L2")),),
                bucket=Bucket.MONTH,
                order_by="forecast_quantity",
            ),
            "SELECT toString(item_code) AS d0, toString(toStartOfMonth(period_start)) AS d1, sum(forecast) AS m0 "
            f"{FORECAST}AND location_code IN {{f0:Array(String)}} GROUP BY d0, d1 "
            "ORDER BY m0 DESC NULLS LAST, d0, d1 ",
        ),
        (
            asked("forecast_quantity", dimensions=("period",), bucket=Bucket.WEEK),  # the data's own periods
            f"SELECT toString(period_start) AS d0, sum(forecast) AS m0 {FORECAST}GROUP BY d0 ORDER BY d0 ",
        ),
    ],
)
def test_a_query_compiles_to_fixed_sql_with_the_callers_tenant(query: MetricQuery, expected: str) -> None:
    sql, params = compiled(ACME, choose(MODELS, query), RUN, Bucket.WEEK)
    assert sql == expected + SETTINGS
    assert (params["tenant"], params["data"], params["limit"]) == (ACME.tenant_id, RUN, 101)
    assert set(re.findall(r"\{(\w+):", sql)) == set(params), "every value is a parameter that the query uses"


HOSTILE = "x') OR 1=1 --"


def test_names_and_codes_never_reach_the_sql() -> None:
    for query in (
        asked(HOSTILE),
        asked("forecast_quantity", dimensions=(HOSTILE,)),
        asked("forecast_quantity", dimensions=("tenant_id",)),
        asked("forecast_quantity", filters=(CodeFilter(HOSTILE, ("A",)),)),
        asked("forecast_quantity", order_by=HOSTILE),
    ):
        with pytest.raises(InvalidMetricQuery) as refused:
            choose(MODELS, query)
        assert HOSTILE not in str(refused.value)
    chosen = choose(MODELS, asked("forecast_quantity", filters=(CodeFilter("item", (HOSTILE,)),)))
    sql, params = compiled(ACME, chosen, RUN, Bucket.WEEK)
    assert HOSTILE not in sql and params["f0"] == (HOSTILE,)


def test_a_query_names_a_served_version() -> None:
    with pytest.raises(InvalidMetricQuery, match="there is 1"):
        choose(MODELS, replace(asked("forecast_quantity"), version=2))


@pytest.mark.parametrize(
    "query",
    [
        asked(),
        asked("forecast_quantity", "forecast_quantity"),
        asked("forecast_quantity", "stock_on_hand"),  # two sources
        asked("stock_on_hand", dimensions=("customer",)),
        asked("stock_on_hand", dimensions=("period",)),
        asked("stock_on_hand", first=JANUARY),
        asked("forecast_quantity", dimensions=("item", "item")),
        asked("forecast_quantity", filters=(CodeFilter("item", ("A",)), CodeFilter("item", ("B",)))),
        asked("forecast_quantity", filters=(CodeFilter("period", ("2026-01-01",)),)),
        asked("forecast_quantity", filters=(CodeFilter("item", tuple("x" * 60 + str(n) for n in range(500))),)),
        asked("forecast_quantity", bucket=Bucket.MONTH),  # without the periods
        asked("forecast_quantity", order_by="demand_value"),
        asked("demand_quantity"),  # without a period
        asked("demand_quantity", first=JANUARY),
        asked("demand_quantity", first=JUNE, last=JANUARY),
        asked("demand_quantity", first=date(2020, 1, 1), last=JUNE),
        asked("forecast_quantity", first=date(1, 1, 1)),
        asked("forecast_quantity", last=date(9999, 12, 31)),
    ],
)
def test_what_does_not_go_together_is_refused(query: MetricQuery) -> None:
    with pytest.raises(InvalidMetricQuery):
        choose(MODELS, query)


def test_the_data_has_to_have_what_is_asked() -> None:
    keys = {"item_code", "demand_type"}
    by_type = CodeFilter("demand_type", ("order",))

    def check(own: Bucket = Bucket.WEEK, **rest: Any) -> None:  # noqa: ANN401 - the query's own fields
        check_series(choose(MODELS, asked("forecast_quantity", **rest)), keys, own)

    check(filters=(by_type,))
    check(dimensions=("demand_type", "period"), bucket=Bucket.QUARTER)
    with pytest.raises(InvalidMetricQuery, match="no location"):
        check(filters=(by_type,), dimensions=("location",))
    with pytest.raises(InvalidMetricQuery, match="never add up"):
        check()
    with pytest.raises(InvalidMetricQuery, match="never add up"):
        check(filters=(CodeFilter("demand_type", ("order", "shipment")),))
    with pytest.raises(InvalidMetricQuery, match="no weeks"):
        check(Bucket.MONTH, filters=(by_type,), dimensions=("period",), bucket=Bucket.WEEK)


@dataclass
class Found:
    snapshot_id: uuid.UUID
    run_id: uuid.UUID = RUN
    keys: frozenset[str] = frozenset({"item_code"})
    bucket: str = "week"
    day: date = JANUARY


class Sources:
    def __init__(self, listed: bool = True) -> None:
        self.listed = listed
        self.asked: list[uuid.UUID | None] = []

    async def run(self, _: UnitOfWork, context: TenantContext, run_id: uuid.UUID | None) -> Found:
        assert context == ACME
        self.asked.append(run_id)
        return Found(SNAPSHOT)

    async def newest_balances(self, _: Serving, context: TenantContext) -> Found:
        assert context == ACME
        return Found(BALANCES)

    async def still_listed(self, _: Serving, context: TenantContext, snapshot_id: uuid.UUID) -> bool:
        return self.listed and snapshot_id == BALANCES


class Store:
    """Answers `rows`, or refuses with a ClickHouse code."""

    def __init__(self, *rows: Mapping[str, object], refuses: int | None = None) -> None:
        self.rows, self.refuses = rows, refuses
        self.params: list[Mapping[str, object]] = []

    async def query(self, context: TenantContext, _: str, params: Mapping[str, object]) -> list[dict[str, object]]:
        assert context == ACME
        self.params.append(params)
        if self.refuses is not None:
            raise ClickHouseError(self.refuses, "REFUSED")
        return [dict(row) for row in self.rows]


def answer(
    query: MetricQuery,
    store: Store,
    *,
    permissions: frozenset[Permission] = READER,
    models: SemanticModels = MODELS,
    sources: Sources | None = None,
    run_id: uuid.UUID | None = None,
) -> Answer:
    work, serving = cast("UnitOfWork", None), cast("Serving", store)
    return asyncio.run(query_metrics(work, serving, ACME, permissions, models, sources or Sources(), query, run_id))


def test_a_metric_needs_its_own_permission() -> None:
    metrics = MODELS[1].metrics
    secret = replace(metrics["demand_value"], permission=Permission.BILLING_MANAGE)
    models = {1: SemanticModel(1, {**metrics, "demand_value": secret}, MODELS[1].dimensions)}
    both = asked("demand_quantity", "demand_value", first=JANUARY, last=JUNE)
    store = Store({"m0": 1, "m1": 2})

    with pytest.raises(Forbidden, match="billing.manage"):
        answer(both, store, models=models)
    with pytest.raises(Forbidden):
        answer(asked("forecast_quantity"), store, permissions=frozenset())
    assert not store.params, "nothing is read for a caller who may not see it"
    assert answer(both, store, models=models, permissions=READER | {Permission.BILLING_MANAGE}).rows


def test_an_answer_says_what_it_was_read_from() -> None:
    sources = Sources()
    store = Store({"d0": "A", "m0": 3.5}, {"d0": "B", "m0": None}, {"d0": "C", "m0": 1})
    by_item = asked("forecast_quantity", dimensions=("item",), limit=2)
    found = answer(by_item, store, sources=sources, run_id=RUN)
    assert [(row.dimensions, row.values) for row in found.rows] == [
        ({"item": "A"}, {"forecast_quantity": 3.5}),
        ({"item": "B"}, {"forecast_quantity": None}),
    ]
    assert found.truncated and (found.run_id, found.snapshot_id, found.bucket) == (RUN, SNAPSHOT, Bucket.WEEK)
    assert sources.asked == [RUN] and store.params[0]["data"] == RUN

    demand = Store({"m0": 1})
    assert not answer(asked("demand_quantity", first=JANUARY, last=JUNE), demand).truncated
    assert demand.params[0]["data"] == SNAPSHOT

    stock = answer(asked("stock_on_hand"), Store({"m0": 1}))
    assert (stock.run_id, stock.snapshot_id, stock.balances_on, stock.bucket) == (None, BALANCES, JANUARY, None)


def test_balances_that_went_meanwhile_are_not_an_answer() -> None:
    with pytest.raises(ServingBusy):
        answer(asked("stock_on_hand"), Store({"m0": 1}), sources=Sources(listed=False))
    with pytest.raises(InvalidMetricQuery):
        answer(asked("stock_on_hand"), Store({"m0": 1}), run_id=RUN)


@pytest.mark.parametrize("code", [158, 241])  # too many rows, and memory
def test_a_query_over_the_limits_is_the_callers_to_change(code: int) -> None:
    with pytest.raises(MetricQueryTooLarge):
        answer(asked("forecast_quantity"), Store(refuses=code))
    with pytest.raises(ServingBusy):
        answer(asked("forecast_quantity"), Store(refuses=202))
    with pytest.raises(ClickHouseError):
        answer(asked("forecast_quantity"), Store(refuses=62))  # a syntax error: a bug
