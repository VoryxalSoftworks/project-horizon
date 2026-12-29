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
from horizon.core.data_scope import DataScope, Limit, ScopeMissing, check_limited, use_scope
from horizon.core.data_scope import Dimension as Hierarchy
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
from horizon.modules.copilot.infrastructure.metric_reads import MAX_ROWS_READ, compiled
from horizon.modules.planning import api as planning

MODELS = load_models()
ACME = TenantContext(uuid.UUID(int=7))
RUN, SNAPSHOT, BALANCES, PLAN = (uuid.UUID(int=number) for number in range(1, 5))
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
    sql, params = compiled(ACME, choose(MODELS, query), RUN, Bucket.WEEK, {})
    assert sql == expected + SETTINGS
    assert (params["tenant"], params["data"], params["limit"]) == (ACME.tenant_id, RUN, 101)
    assert set(re.findall(r"\{(\w+):", sql)) == set(params), "every value is a parameter that the query uses"


@pytest.mark.parametrize("metric", ["forecast_quantity", "demand_quantity", "stock_on_hand"])
def test_the_scope_is_in_every_query(metric: str) -> None:
    south, retail = Limit(Hierarchy.LOCATION, 3, ("South",)), Limit(Hierarchy.CHANNEL, 1, ("Retail",))
    days = {"first": JANUARY, "last": JUNE} if metric == "demand_quantity" else {}
    chosen, version = choose(MODELS, asked(metric, **days)), uuid.uuid4()
    whole, _ = compiled(ACME, chosen, RUN, Bucket.WEEK, {})
    with use_scope(DataScope(uuid.uuid4(), (south, retail))):
        sql, params = compiled(ACME, chosen, RUN, Bucket.WEEK, {Hierarchy.LOCATION: version})
        check_limited(sql, params)
        with pytest.raises(ScopeMissing):
            check_limited(whole, params)
    of_location = "location_code IN (SELECT member_code FROM hierarchy_members"
    assert f"{of_location} WHERE {OF_TENANT} AND hierarchy_version_id = {{scope_location_version:UUID}}" in sql
    assert params["scope_location_version"] == version
    never = "empty({scope_channel:Array(String)})"  # stock is of no channel
    assert (never if metric == "stock_on_hand" else "channel_code IN {scope_channel:Array(String)}") in sql


HOSTILE = "x') OR 1=1 --"


def test_names_and_codes_never_reach_the_sql() -> None:
    for query in (
        asked(HOSTILE),
        asked("forecast_quantity", dimensions=(HOSTILE,)),
        asked("forecast_quantity", dimensions=("tenant_id",)),
        asked("forecast_quantity", filters=(CodeFilter(HOSTILE, ("A",)),)),
        asked("plan_quantity", dimensions=(f"product_level_{HOSTILE}",)),
        asked("plan_quantity", filters=(CodeFilter("region", ("South",)),)),  # a tenant's own word for a level
        asked("forecast_quantity", order_by=HOSTILE),
    ):
        with pytest.raises(InvalidMetricQuery) as refused:
            choose(MODELS, query)
        assert HOSTILE not in str(refused.value)
    chosen = choose(MODELS, asked("forecast_quantity", filters=(CodeFilter("item", (HOSTILE,)),)))
    sql, params = compiled(ACME, chosen, RUN, Bucket.WEEK, {})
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
        asked("forecast_quantity", "plan_quantity"),
        asked("forecast_quantity", dimensions=("location_level_2",)),  # a run is of no version of a hierarchy
        asked("demand_quantity", first=JANUARY, last=JUNE, filters=(CodeFilter("product_level_3", ("P",)),)),
        asked("stock_on_hand", dimensions=("product_level_2",)),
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

    async def snapshot_of(self, _: UnitOfWork, context: TenantContext, run_id: uuid.UUID) -> uuid.UUID:
        assert (context, run_id) == (ACME, RUN)
        return SNAPSHOT


class Plans:
    """Answers `rows` for a plan, and for a run that one is built on when there are `run_rows`."""

    def __init__(self, *rows: planning.AnswerRow, run_rows: tuple[planning.AnswerRow, ...] | None = None) -> None:
        self.rows, self.run_rows = rows, run_rows
        self.asked: list[tuple[uuid.UUID | None, planning.Question]] = []

    async def plan(
        self, _: UnitOfWork, serving: Serving, context: TenantContext, version: uuid.UUID | None, of: planning.Question
    ) -> planning.PlanAnswer:
        assert context == ACME
        if any(one.level > 5 for one in of.levels):
            raise planning.InvalidGridQuery("the plan's hierarchy has no level that high")
        self.asked.append((version, of))
        return planning.PlanAnswer(version or PLAN, RUN, of.bucket or planning.Bucket.WEEK, self.rows, 4, pending=True)

    async def run(
        self, _: UnitOfWork, serving: Serving, context: TenantContext, run_id: uuid.UUID, of: planning.Question
    ) -> tuple[planning.AnswerRow, ...] | None:
        assert (context, run_id) == (ACME, RUN)
        self.asked.append((None, of))
        return self.run_rows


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
    plans: Plans | None = None,
    run_id: uuid.UUID | None = None,
    plan_version_id: uuid.UUID | None = None,
) -> Answer:
    work, serving = cast("UnitOfWork", None), cast("Serving", store)
    read = (sources or Sources(), plans or Plans())
    return asyncio.run(query_metrics(work, serving, ACME, permissions, models, *read, query, run_id, plan_version_id))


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


def test_a_plan_is_asked_for_its_levels_and_answers_with_its_edits() -> None:
    plans = Plans(
        planning.AnswerRow(("South", "2026-01-01"), (5.0, 4.0)),
        planning.AnswerRow((None, "2026-01-01"), (1.0, 1.0)),
        planning.AnswerRow((None, "2026-02-01"), (1.0, 1.0)),
    )
    query = asked(
        "plan_quantity",
        "plan_forecast_quantity",
        dimensions=("location_level_3", "period"),
        filters=(
            CodeFilter("item", ("A",)),
            CodeFilter("product_level_5", ("P",)),
            CodeFilter("demand_type", ("pos",)),
        ),
        bucket=Bucket.MONTH,
        order_by="plan_forecast_quantity",
        limit=2,
    )
    found = answer(query, Store(), plans=plans)

    product, location = planning.Hierarchy.PRODUCT, planning.Hierarchy.LOCATION
    assert plans.asked == [
        (
            None,
            planning.Question(
                measures=(planning.Measure.CONSENSUS, planning.Measure.STATISTICAL),
                by=(planning.Level(location, 3), planning.Key.PERIOD),
                filters=(
                    planning.Filter(planning.Level(product, 1), ("A",)),
                    planning.Filter(planning.Level(product, 5), ("P",)),
                ),
                demand_types=("pos",),
                bucket=planning.Bucket.MONTH,
                first=None,
                last=None,
                order_by=1,
                limit=3,  # one more, to tell whether there are more
                max_rows_read=MAX_ROWS_READ,
            ),
        )
    ]
    assert [(dict(row.dimensions), dict(row.values)) for row in found.rows] == [
        ({"location_level_3": "South", "period": "2026-01-01"}, {"plan_quantity": 5, "plan_forecast_quantity": 4}),
        ({"location_level_3": None, "period": "2026-01-01"}, {"plan_quantity": 1, "plan_forecast_quantity": 1}),
    ]
    assert found.truncated and found.plan is not None
    assert (found.plan.version_id, found.plan.edits_seq, found.plan.edits_pending) == (PLAN, 4, True)
    assert (found.run_id, found.snapshot_id, found.bucket) == (RUN, SNAPSHOT, Bucket.MONTH)


def test_a_level_the_plan_lacks_is_refused() -> None:
    assert answer(asked("plan_quantity", dimensions=("product_level_5",)), Store()).rows == ()
    for beyond in ({"dimensions": ("product_level_6",)}, {"filters": (CodeFilter("channel_level_8", ("H",)),)}):
        with pytest.raises(InvalidMetricQuery, match="has no level"):
            answer(asked("plan_quantity", **beyond), Store())


def test_a_plan_and_a_run_are_not_named_for_each_other() -> None:
    with pytest.raises(InvalidMetricQuery, match="run_id"):
        answer(asked("plan_quantity"), Store(), run_id=RUN)
    for metric in ("forecast_quantity", "stock_on_hand"):
        with pytest.raises(InvalidMetricQuery, match="plan_version_id"):
            answer(asked(metric), Store({"m0": 1}), plan_version_id=PLAN)
    named = Plans()
    assert answer(asked("plan_quantity"), Store(), plans=named, plan_version_id=RUN).plan is not None
    assert named.asked[0][0] == RUN


def test_the_forecast_of_a_planned_run_is_read_by_series() -> None:
    store = Store({"m0": 9})
    planned = Plans(run_rows=(planning.AnswerRow(("A",), (9.0,)), planning.AnswerRow((None,), (2.0,))))
    found = answer(asked("forecast_quantity", dimensions=("item",)), store, plans=planned)
    assert not store.params and planned.asked[0][1].measures == (planning.Measure.STATISTICAL,)
    # An empty code stays what the rows by period have for it.
    assert [(row.dimensions["item"], row.values["forecast_quantity"]) for row in found.rows] == [("A", 9), ("", 2)]
    assert (found.run_id, found.plan) == (RUN, None)
    assert answer(asked("forecast_quantity"), store).rows and store.params  # a run without a plan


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
