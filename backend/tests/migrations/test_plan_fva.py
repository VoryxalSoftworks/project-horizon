"""The forecast value added of a frozen plan (issue #32, 05-planning-engine §6), through the API and from ClickHouse:
what was forecast, edited and sold is written by hand, so every error is known. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import random
import uuid
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import AsyncExitStack
from datetime import UTC, datetime, time, timedelta
from itertools import product as every
from types import SimpleNamespace
from typing import Any

import pytest
import test_plan_grid
from temporalio.worker import Worker
from test_demand_snapshots import committed
from test_ingestion import grants
from test_plan_adjustments import Plan, Run
from test_plan_grid import KEYS, MEMBERS, WEEKS, Grid, build, forecast_rows, node, series

from horizon.core.canonical.contracts import Grain
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.permissions import APPROVER, VIEWER
from horizon.core.schedules import run_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints.scheduler import starters
from horizon.entrypoints.worker import _grid_activities
from horizon.modules.forecasting import api as forecasting
from horizon.modules.ingestion import api as ingestion
from horizon.modules.planning import api as planning
from horizon.modules.planning.application import fva_measure
from horizon.modules.planning.application.fva_measure import Stores, measure_plan, measure_plans
from horizon.modules.planning.domain.fva import awaited
from horizon.modules.planning.domain.grid import Bucket
from horizon.modules.planning.infrastructure import fva_reads, fva_table

pytestmark = [pytest.mark.integration, pytest.mark.slow]

NOW = datetime.combine(WEEKS[0] + timedelta(weeks=8), time(12), tzinfo=UTC)
BEFORE = datetime.combine(WEEKS[0] - timedelta(days=3), time(12), tzinfo=UTC)
Actual = tuple[float, str] | None  # what was sold in a period and its state; None: no record
Actuals = dict[tuple[str, ...], list[Actual]]  # by series, by week


def key(keys: dict[str, str]) -> tuple[str, ...]:
    return tuple(keys[name] for name in KEYS)


ALL = [dict(zip(KEYS, one, strict=True)) for one in every(*(MEMBERS[name] for name in KEYS))]
FREE = [one for one in ALL if one not in series()]
SKUS = [next(one for one in FREE if one["product"] == item) for item in ("I0", "I1", "I2", "I3")]  # one category
FORECAST, EXAMPLE = (80.0, 70.0, 10.0, 20.0), ((100.0, "observed"), (50.0, "observed"), None, (5.0, "censored"))


def sales(weeks: int, seed: int) -> Actuals:
    """Of each series of the forecast, some without a record and some censored, and of the example's in week 1."""
    pick = random.Random(seed)  # noqa: S311 - test data
    found: Actuals = {}
    for keys in series():
        found[key(keys)] = [
            None
            if (kind := pick.random()) < 0.2
            else (float(pick.randint(0, 900)), "censored" if kind < 0.35 else "observed")
            for _ in range(weeks)
        ]
    for keys, sold in zip(SKUS, EXAMPLE, strict=True):
        found[key(keys)] = [sold, *[None] * (weeks - 1)]
    return found


def upload(actuals: Actuals, first: int = 0) -> tuple[bytes, ingestion.ColumnMapping]:
    lines = [",".join([*KEYS.values(), "week", "qty", "state"])]
    for codes, weeks in actuals.items():
        for place, sold in enumerate(weeks, start=first):
            if sold is not None:
                day = WEEKS[0] + timedelta(weeks=place)
                lines.append(",".join([*codes, day.isoformat(), str(sold[0]), sold[1]]))
    mapping = ingestion.ColumnMapping(
        dataset="demand_history",
        columns={
            **{code: code for code in KEYS.values()},
            "period_start": "week",
            "quantity": "qty",
            "observation_state": "state",
        },
        constants={},
        grain=Grain(frozenset(KEYS.values()), "week"),
    )
    return ("\n".join(lines) + "\n").encode(), mapping


PAST: Actuals = {key(keys): [(5.0, "observed")] for keys in ALL}
FIRST_SALES, CORRECTED = sales(2, seed=1), sales(3, seed=2)
snapshots: dict[str, ingestion.DemandSnapshot] = {}


@pytest.fixture(scope="module")
def grid(file_stack: Any) -> Iterator[Run]:  # noqa: ANN401
    """The stack of the other plan tests. The tenant also has the snapshot that the runs are made from, one with two
    weeks of the plan sold, and one that corrects them and has a third. They are committed here: what loads settings
    inside a test would reach the local defaults, and not this file's databases."""
    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(build(file_stack, opened))
            made.api.app.state.rate_limiter = None  # one caller makes every request of this file
            for name, body in (("past", upload(PAST, -1)), ("sold", upload(FIRST_SALES)), ("fixed", upload(CORRECTED))):
                snapshots[name] = runner.run(committed(made.acme, *body))
            made.snapshot_id = snapshots["past"].id
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


async def snapshot_of_run(unit_of_work: UnitOfWork, context: TenantContext, run_id: uuid.UUID) -> uuid.UUID:
    return (await forecasting.get_run(unit_of_work, context, run_id)).snapshot_id


async def freeze(plan: Plan, by: dict[int, str], published: datetime = BEFORE) -> None:
    """Freeze the plan as one published at `published`, whose edits were made by these."""
    for move in ("submit", "publish", "freeze"):
        headers = plan.grid.api.caller(plan.grid.acme, ("demand-planner", APPROVER)) | {"If-Match": "*"}
        moved = await plan.grid.api.http.post(f"/v1/plan-versions/{plan.id}:{move}", headers=headers)
        assert moved.status_code == 200, moved.text
    admin, version = plan.grid.admin, uuid.UUID(plan.id)
    await admin.execute("SET session_replication_role = replica")  # the triggers keep both from changing
    await admin.execute("UPDATE planning.plan_versions SET published_at = $2 WHERE id = $1", version, published)
    for seq, who in by.items():
        await admin.execute(
            "UPDATE planning.adjustments SET created_by = $3 WHERE plan_version_id = $1 AND seq = $2", version, seq, who
        )
    await admin.execute("SET session_replication_role = origin")


async def measure(plan: Plan, snapshot: str = "sold", now: datetime = NOW, times: int = 1) -> bool:
    """As if `snapshot` were the newest; `times` of them at once. Whether one of them wrote its result."""
    g = plan.grid
    stores = Stores(g.work, g.storage, g.serving.clickhouse, g.serving.identities)
    async with g.work.transaction(g.acme) as connection:
        frozen = await fva_table.get_frozen(connection, uuid.UUID(plan.id))
        assert frozen is not None

    async def newest(*_: object) -> ingestion.DemandSnapshot:
        return snapshots[snapshot]

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(ingestion, "latest_demand_snapshot", newest)
        done = await asyncio.gather(
            *(measure_plan(stores, g.acme, frozen, now=now, snapshot_of_run=snapshot_of_run) for _ in range(times))
        )
    return any(done)


async def ask(plan: Plan, level: tuple[str, int] | None = None, *roles: str) -> dict[str, Any]:
    params = {} if level is None else {"hierarchy": level[0], "level": level[1]}
    answer = await plan.ask("GET", "/fva", *(roles or (APPROVER,)), params=params)
    assert answer.status_code == 200, answer.text
    return answer.json()  # type: ignore[no-any-return]


def errors(
    plan: Plan, actuals: Actuals, order: Sequence[int], by: dict[int, str], at: Any, first: int, weeks: int
) -> Any:  # noqa: ANN401
    """The errors of the forecast and of the plan by week, and what each adjuster took from them, made here."""
    base = [[float(place * 10 + lag) for lag in range(1, 7)] for place in range(len(series()))]
    before, after = [0.0] * weeks, [0.0] * weeks
    gained: dict[str, list[float]] = defaultdict(lambda: [0.0] * weeks)
    for week in range(weeks):
        place_of = first + week
        value: dict[Any, float] = defaultdict(float)
        sold: dict[Any, float] = defaultdict(float)
        known = []
        for place, keys in enumerate(series()):
            actual = actuals[key(keys)][place_of]
            if actual is not None and actual[1] == "observed":
                known.append((place, at(keys)))
                value[at(keys)] += base[place][place_of]
                sold[at(keys)] += actual[0]
        error = sum(abs(value[one] - sold[one]) for one in value)
        before[week] = error
        for seq in order:
            for place, one in known:
                value[one] += plan.added[seq][place][place_of]
            now = sum(abs(value[one] - sold[one]) for one in value)
            gained[by[seq]][week] += error - now
            error = now
        after[week] = error
    return before, after, dict(gained)


shared: list[uuid.UUID] = []  # the run of the plans of `edited`


async def loaded(g: Grid, run_id: uuid.UUID) -> Plan:
    plan = Plan(g, await g.plan(run_id))
    await g.load(plan.id)
    return plan


async def edited(g: Grid) -> tuple[Plan, dict[int, str], list[int]]:
    """A frozen plan with edits of three adjusters over each other, one of them undone."""
    if not shared:
        shared.append(await g.run())
    plan = await loaded(g, shared[0])
    plan.numbers = [[float(place * 10 + lag) for lag in range(1, 7)] for place in range(len(series()))]
    seqs = []
    for operation, value, *scope in (
        ("scale", 1.4, ("product", 3, ["PR3-0"])),
        ("scale", 0.5, ("location", 1, ["L1"])),
        ("scale", 3.0, ("customer", 1, ["C0"])),
        ("delta", 5000.0, ("product", 1, ["I1", "I5"])),
        ("scale", 0.8),
    ):
        edit = await plan.edit(operation, value, *scope)
        seqs.append(edit["seq"])
        if value == 3.0:
            await plan.undo(edit)
            seqs.pop()
    by = dict(zip(seqs, ("ana", "bia", "ana", "cid"), strict=True)) | {3: "duda", 4: "duda"}
    await freeze(plan, by)
    return plan, by, seqs


def check(found: dict[str, Any], expected: Any, weeks: int) -> None:  # noqa: ANN401
    before, after, gained = expected
    assert len(found["periods"]) == weeks
    for name, wanted in (("forecast_error", before), ("plan_error", after)):
        assert [one["units"] for one in found[name]["by_period"]] == pytest.approx(wanted, rel=1e-9, abs=1e-6), name
    shown = {one["person"]["user_id"]: one["added"] for one in found["adjusters"]}
    assert set(shown) == set(gained)
    for who, wanted in gained.items():
        assert [one["units"] for one in shown[who]["by_period"]] == pytest.approx(wanted, rel=1e-9, abs=1e-6), who
    assert sum(one["units"] for one in shown.values()) == pytest.approx(found["added"]["units"])


LEVELS = [None, ("product", 1), ("product", 3), ("location", 1), ("location", 2), ("customer", 8), ("channel", 1)]


def of(level: tuple[str, int] | None) -> Any:  # noqa: ANN401
    return key if level is None else lambda keys: node(level[0], keys[level[0]], level[1])


def test_the_worked_example_through_the_api(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        rows = [
            {**row, **dict(zip(KEYS.values(), key(keys), strict=True)), "forecast": value}
            for keys, value in zip(SKUS, FORECAST, strict=True)
            for row in forecast_rows()[: len(WEEKS)]
        ]
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(test_plan_grid, "forecast_rows", lambda _: rows)
            plan = await loaded(g, await g.run())
        g.rows = forecast_rows()
        week = {"first": WEEKS[0].isoformat(), "last": WEEKS[0].isoformat()}
        assert (await plan.post("delta", 30, ("product", 1, ["I0"]), **week)).status_code == 202
        await plan.apply()
        assert (await plan.post("set_total", 40, ("product", 1, ["I1"]), **week)).status_code == 202
        await plan.apply()
        assert (await ask(plan))["awaits"] == "freeze"
        await freeze(plan, {1: "p1", 2: "p2"})
        waiting = await ask(plan)
        assert (waiting["measured_at"], waiting["periods"], waiting["adjusters"]) == (None, [], [])
        why = awaited(WEEKS[0], len(WEEKS), Bucket.WEEK, published=BEFORE, now=datetime.now(UTC))
        assert (waiting["awaits"], waiting["expected_from"]) == (why[0].value, why[1] and why[1].isoformat())
        assert await measure(plan)
        assert (await ask(plan))["awaits"] is None

        for level, forecast, after, parts in (
            (None, 26.67, 13.33, (6.67, 6.67)),
            (("product", 1), 26.67, 13.33, (6.67, 6.67)),
            (("product", 3), 0.0, 0.0, (-20.0, 20.0)),
        ):
            found = await ask(plan, level)
            assert found["periods"][0] == WEEKS[0].isoformat()
            assert (found["sold"][0], found["compared"][0], found["missing"][0], found["censored"][0]) == (150, 2, 1, 1)
            assert [round(found[name]["percent"], 2) for name in ("forecast_error", "plan_error")] == [forecast, after]
            assert [round(one["added"]["percent"], 2) for one in found["adjusters"]] == list(parts), level
            assert found["added"]["percent"] == pytest.approx(
                sum(one["added"]["percent"] for one in found["adjusters"])
            )
            assert found["plan_error"]["by_period"][1]["percent"] is None  # nothing is known of the second week

    grid(scenario)


def test_slices_give_the_same_result_as_one(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        plan, by, order = await edited(g)
        assert await measure(plan)
        whole = [await ask(plan, level) for level in LEVELS]
        for level, found in zip(LEVELS, whole, strict=True):
            check(found, errors(plan, FIRST_SALES, order, by, of(level), 0, 2), 2)
        await g.admin.execute("DELETE FROM planning.plan_accuracy WHERE plan_version_id = $1", uuid.UUID(plan.id))
        for most, rows, nodes in ((7, 1000, 10), (3, 5, 2)):  # the last cuts items too
            monkeypatch.setattr(fva_reads, "SERIES", most)
            monkeypatch.setattr(fva_reads, "ROWS", rows)
            monkeypatch.setattr(fva_measure, "NODES_AT_ONCE", nodes)
            assert await measure(plan)
            for level, found in zip(LEVELS, whole, strict=True):
                again = await ask(plan, level)
                check(again, errors(plan, FIRST_SALES, order, by, of(level), 0, 2), 2)
                assert again["compared"] == found["compared"] and again["sold"] == pytest.approx(found["sold"])
            await g.admin.execute("DELETE FROM planning.plan_accuracy WHERE plan_version_id = $1", uuid.UUID(plan.id))

    grid(scenario)


def test_missing_and_censored_are_left_out_of_every_side(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, _, _ = await edited(g)
        assert await measure(plan)
        found = await ask(plan, ("location", 1))
        for week in range(2):
            sold = [FIRST_SALES[key(keys)][week] for keys in series()]
            states = [None if one is None else one[1] for one in sold]
            counts = (states.count("observed"), states.count(None), states.count("censored"))
            assert tuple(found[name][week] for name in ("compared", "missing", "censored")) == counts
            assert found["sold"][week] == sum(one[0] for one in sold if one is not None and one[1] == "observed")

    grid(scenario)


def test_a_correction_replaces_the_result(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, by, order = await edited(g)
        assert await measure(plan)
        assert not await measure(plan)  # the same snapshot
        assert await measure(plan, "fixed", NOW + timedelta(weeks=1))
        for level in LEVELS:
            check(await ask(plan, level), errors(plan, CORRECTED, order, by, of(level), 0, 3), 3)
        found = await ask(plan)
        assert found["snapshot_version"] == snapshots["fixed"].version
        assert not await measure(plan, "sold")  # an older one never takes its place

    grid(scenario)


def test_periods_begun_before_publication_do_not_count(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, by, order = await edited(g)
        late = datetime.combine(WEEKS[1], time(12), tzinfo=UTC)
        await g.admin.execute("SET session_replication_role = replica")
        await g.admin.execute(
            "UPDATE planning.plan_versions SET published_at = $2 WHERE id = $1", uuid.UUID(plan.id), late
        )
        await g.admin.execute("SET session_replication_role = origin")
        assert not await measure(plan)
        assert (await ask(plan))["measured_at"] is None
        assert await measure(plan, "fixed")
        check(await ask(plan, ("product", 3)), errors(plan, CORRECTED, order, by, of(("product", 3)), 2, 1), 1)

    grid(scenario)


def test_only_an_approver_sees_the_names_of_others(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, by, _ = await edited(g)
        assert await measure(plan)
        everybody = {one["person"]["user_id"]: one["added"] for one in (await ask(plan))["adjusters"]}
        assert set(everybody) == {"ana", "bia", "cid"}
        viewer = await ask(plan, None, VIEWER)
        ((person, others),) = [(one["person"], one["added"]["units"]) for one in viewer["adjusters"]]
        assert person is None and others == pytest.approx(viewer["added"]["units"])
        assert not any(name in str(viewer) for name in everybody)

        await g.admin.execute(
            "UPDATE planning.fva_results SET adjuster = 'user-1' WHERE adjuster = 'bia' AND plan_version_id = $1",
            uuid.UUID(plan.id),
        )
        own, rest = (await ask(plan, None, "demand-planner"))["adjusters"]
        assert own["person"]["user_id"] == "user-1" and own["added"] == everybody["bia"] and rest["person"] is None
        assert rest["added"]["units"] == pytest.approx(everybody["ana"]["units"] + everybody["cid"]["units"])

        wrong = await plan.ask("GET", "/fva", VIEWER, params={"hierarchy": "product", "level": 8, "demand_type": "pos"})
        assert (wrong.status_code, wrong.json()["code"]) == (422, "invalid_grid_query")
        assert (await plan.ask("GET", "/fva", VIEWER, params={"level": 2})).status_code == 422
        theirs = await g.ask("GET", f"/plan-versions/{plan.id}/fva", APPROVER, tenant=g.other)
        assert theirs.status_code == 404

    grid(scenario)


def test_two_measurements_at_once_leave_one_result(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, by, order = await edited(g)
        assert await measure(plan, times=2)
        check(await ask(plan, ("product", 3)), errors(plan, FIRST_SALES, order, by, of(("product", 3)), 0, 2), 2)
        count = "SELECT count(*) FROM planning.fva_results WHERE plan_version_id = $1 AND adjuster = ''"
        assert await g.admin.fetchval(count, uuid.UUID(plan.id)) == 1 + 4 * 8

    grid(scenario)


def test_a_plan_that_lost_rows_keeps_its_earlier_result(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, _, _ = await edited(g)
        assert await measure(plan)
        before = await ask(plan, ("product", 3))
        await plan.lose("plan_edits", "seq = 2")
        folded = "INSERT INTO planning.adjustment_folds (tenant_id, plan_version_id, seq, series) VALUES ($1, $2, 2, 0)"
        await g.admin.execute(folded, g.acme.tenant_id, uuid.UUID(plan.id))  # the grid reads the first two from a fold
        with pytest.raises(ProjectionMismatch):
            await measure(plan, "fixed")
        assert await ask(plan, ("product", 3)) == before
        await g.admin.execute("SET session_replication_role = replica")  # out of the way of the other tests
        await g.admin.execute(
            "UPDATE planning.plan_versions SET status = 'superseded', superseded_at = now(), frozen_at = NULL, "
            "frozen_by = NULL WHERE id = $1",
            uuid.UUID(plan.id),
        )
        await g.admin.execute("SET session_replication_role = origin")

    grid(scenario)


def test_a_plan_without_its_hierarchy_or_series_is_not_measured(grid: Run) -> None:
    """Every series would be under no node, or some would be gone, and the scores wrong without a word."""

    async def scenario(g: Grid) -> None:
        plan, _, _ = await edited(g)
        assert await measure(plan)
        before = await ask(plan, ("product", 3))
        version = uuid.UUID(plan.id)
        for kind, query in (
            (
                "hierarchy",
                "SELECT hierarchy_version_id FROM planning.plan_version_hierarchies "
                "WHERE hierarchy = 'product' AND plan_version_id = $1",
            ),
            ("run", "SELECT run_id FROM planning.plan_versions WHERE id = $1"),
        ):
            target = await g.admin.fetchval(query, version)
            change = "UPDATE planning.grid_loads SET rows = rows + $3 WHERE kind = $1 AND target_id = $2"
            await g.admin.execute(change, kind, target, 1)  # as if ClickHouse had lost one
            with pytest.raises(ProjectionMismatch):
                await measure(plan, "fixed")
            await g.admin.execute(change, kind, target, -1)
        assert await ask(plan, ("product", 3)) == before
        assert await measure(plan, "fixed")

    grid(scenario)


def test_the_daily_pass_measures_what_is_due(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, _, _ = await edited(g)
        failing, _, _ = await edited(g)
        s = g.serving
        stores = Stores(g.work, g.storage, s.clickhouse, s.identities)
        asked: list[str] = []

        async def load(_: TenantContext, version_id: uuid.UUID) -> None:
            asked.append(str(version_id))
            if str(version_id) == failing.id:
                raise ProjectionMismatch("lost")
            await g.load(str(version_id))

        async def run(now: datetime) -> int:
            return await measure_plans(stores, g.acme, now=now, load=load, snapshot_of_run=snapshot_of_run)

        assert await run(NOW + timedelta(weeks=60)) == 0 and asked == []  # too old to look at
        with pytest.raises(ProjectionMismatch):  # after the others
            await run(NOW)
        assert {plan.id, failing.id} <= set(asked)
        assert (await ask(plan))["snapshot_version"] == snapshots["fixed"].version
        assert (await ask(failing))["measured_at"] is None
        written = "SELECT measured_at FROM planning.plan_accuracy WHERE plan_version_id = $1"
        at = await g.admin.fetchval(written, uuid.UUID(plan.id))
        with pytest.raises(ProjectionMismatch):
            await run(NOW + timedelta(days=8))
        assert await g.admin.fetchval(written, uuid.UUID(plan.id)) == at  # nothing newer was sold

    grid(scenario)


def test_the_scheduler_and_a_worker_freeze_a_plan_and_measure_it(grid: Run) -> None:
    """From the due rows to the results, with the activities as the projection worker has them."""

    async def scenario(g: Grid) -> None:
        if not shared:
            shared.append(await g.run())
        plan = await loaded(g, shared[0])
        version, s = uuid.UUID(plan.id), g.serving
        for move in ("submit", "publish"):
            headers = g.api.caller(g.acme, ("demand-planner", APPROVER)) | {"If-Match": "*"}
            assert (await g.api.http.post(f"/v1/plan-versions/{plan.id}:{move}", headers=headers)).status_code == 200
        resources = SimpleNamespace(
            unit_of_work=g.work, storage=g.storage, clickhouse=s.clickhouse, identities=s.identities
        )
        activities = _grid_activities(resources)  # type: ignore[arg-type]
        client = g.temporal
        interceptor = TenantGrantInterceptor(grants(), GrantRuns.in_postgres(g.work))
        api: UnitOfWork = g.api.app.state.unit_of_work
        kinds = starters(api, client, grants())
        due = "SELECT due_at FROM core.due_work WHERE tenant_id = $1 AND kind = $2 AND item_id = $3"
        # A tick takes five rows of a tenant: those of the other tests' plans go, which were frozen by hand.
        others = "DELETE FROM core.due_work WHERE kind = $1 AND item_id <> $2"
        await g.admin.execute(others, planning.FREEZE_KIND, plan.id)
        async with Worker(
            client,
            task_queue=PROJECTION_TASK_QUEUE,
            workflows=list(planning.GRID_WORKFLOWS),
            activities=activities,
            interceptors=[interceptor],
        ):
            for kind, item in ((planning.FREEZE_KIND, plan.id), (planning.ACCURACY_KIND, "all")):
                at = await g.admin.fetchval(due, g.acme.tenant_id, kind, item)
                key = f"{item}.{int(at.timestamp())}" if kind == planning.FREEZE_KIND else at.date().isoformat()
                tick = await run_due(api.engine, {kind: kinds[kind]})
                assert tick.started >= 1 and tick.failed == 0
                handle = client.get_workflow_handle(workflow_id(str(g.acme.tenant_id), kind, key))
                found = await asyncio.wait_for(handle.result(), 60)
                assert found is True if kind == planning.FREEZE_KIND else found == 0, kind
        assert (await plan.ask("GET", "")).json()["status"] == "frozen"
        # The plan's periods began before it was published, and long ago: there is nothing to measure.
        assert (
            await g.admin.fetchval("SELECT count(*) FROM planning.plan_accuracy WHERE plan_version_id = $1", version)
            == 0
        )

    grid(scenario)
