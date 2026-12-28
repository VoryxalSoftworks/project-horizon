"""The inventory health of a run (issue #489): its levels next to the newest stock balances, through the API. Run
`make up` first, then `pytest -m integration`."""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import UTC, date, datetime
from typing import Any

import pytest
from test_backtest_runs import week
from test_demand_snapshots import committed as committed_demand
from test_forecast_runs import ACTOR
from test_ingestion import new_tenant
from test_inventory_balances import stock
from test_inventory_policies import registered, sales
from test_inventory_snapshots import SMALL, committed
from test_run_inventory_policies import policy, project, store
from test_run_reads import Review, reviewing
from test_segments import BY_CUSTOMER

from horizon.core.canonical.contracts import Grain
from horizon.core.clickhouse import ClickHouse, ClickHouseError, provision_retention, provision_tenant
from horizon.core.http.pagination import encode_cursor, query_digest
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting.application import runs
from horizon.modules.forecasting.domain.inventory_health import Balances
from horizon.modules.forecasting.infrastructure import health_reads, serving_reads
from horizon.modules.ingestion import api as ingestion

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

MEMORY_LIMIT = 241
FULL = ingestion.ColumnMapping(
    dataset="inventory_snapshot",
    columns={
        **{"item_code": "sku", "location_code": "branch", "snapshot_date": "day", "on_hand": "qty"},
        **{"in_transit": "transit", "allocated": "allocated", "blocked": "blocked", "on_order": "ordered"},
    },
    grain=Grain(frozenset({"item_code", "location_code"}), "week"),
)


def levels(item: str, location: str | None, segment: str = "AX", *, daily: float = 2.0) -> dict[str, Any]:
    """14 days of lead time and 7 of review: a reorder point of 40 and an order-up-to level of 60, at 2 a day."""
    return policy(
        item,
        location,
        segment=segment,
        uncomputed=None,
        lead_time_days=14.0,
        lead_time_basis="default",
        expected_demand=21 * daily,
        lead_time_demand=14 * daily,
        deviation=1.0,
        method="gamma",
        reorder_point=20 * daily,
        order_up_to=30 * daily,
        safety_stock=9 * daily,
    )


async def run_with_locations(r: Review) -> uuid.UUID:
    """A completed run whose demand has locations, not loaded yet."""
    snapshot = await committed_demand(r.acme, sales(), BY_CUSTOMER)
    run_id = await registered(r.work, r.acme, snapshot)
    digest = await runs.verify_run(r.storage, r.acme, run_id, await runs.compute_run(r.work, r.storage, r.acme, run_id))
    await runs.complete_run(r.work, r.acme, run_id, digest, actor=ACTOR)
    return run_id


async def balances(r: Review, data: bytes, mapping: ingestion.ColumnMapping = SMALL) -> ingestion.InventorySnapshot:
    snapshot = await committed(r.acme, data, mapping)
    s = r.serving
    await ingestion.load_balances(r.storage, s.clickhouse, s.identities, r.acme, snapshot)
    return snapshot


async def health(r: Review, run_id: uuid.UUID, by: str = "segment", **params: str) -> dict[str, Any]:
    answer = await r.get(f"/forecast-runs/{run_id}/inventory-health", by=by, **params)
    assert answer.status_code == 200, answer.text
    found: dict[str, Any] = answer.json()
    return found


async def listed(r: Review, run_id: uuid.UUID, **params: str) -> list[dict[str, Any]]:
    """Every row of the list, page by page."""
    found, cursor = [], None
    while True:
        more = {"cursor": cursor} if cursor else {}
        answer = await r.get(f"/forecast-runs/{run_id}/inventory-health/item-locations", **params, **more)
        assert answer.status_code == 200, answer.text
        found += answer.json()["items"]
        cursor = answer.json()["next_cursor"]
        if cursor is None:
            return found


def names(rows: list[dict[str, Any]]) -> list[str]:
    return [row["item_code"] for row in rows]


def counts(group: dict[str, Any]) -> dict[str, int]:
    """The states a group has, with how many."""
    states = ("out_of_stock", "at_risk", "excess", "healthy", "no_balance", "no_levels")
    assert group["item_locations"] == sum(group[state] for state in states)
    return {state: group[state] for state in states if group[state]}


def test_each_item_location_has_the_state_its_balance_gives(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    # Of each item: on hand, in transit, allocated and blocked, and its state. The levels are 40 and 60, 2 a day.
    cases: dict[str, tuple[str, str]] = {
        "AT-REORDER": ("40,,,", "healthy"),
        "BELOW-REORDER": ("39,,,", "at_risk"),
        "AT-ORDER-UP-TO": ("60,,,", "healthy"),
        "OVER-ORDER-UP-TO": ("61,,,", "excess"),
        "TRANSIT-HELPS": ("10,30,,", "healthy"),
        "WHAT-IS-ORDERED-HELPS": ("10,,,,30", "healthy"),
        "TRANSIT-IS-NOT-STOCK": ("0,90,,", "out_of_stock"),
        "ALLOCATED": ("50,,11,", "at_risk"),
        "BLOCKED": ("50,,,50", "out_of_stock"),
        "NEGATIVE": ("-5,,,", "out_of_stock"),
    }

    async def scenario(r: Review) -> None:
        run_id = await run_with_locations(r)
        idle = levels("NO-DEMAND", "L1", daily=0.0)
        idle_with_stock = levels("NO-DEMAND-BUT-STOCK", "L1", daily=0.0)
        rows = [levels(item, "L1") for item in cases]
        await store(
            r.storage, r.acme, run_id, *rows, idle, idle_with_stock, levels("NOT-SENT", "L1"), policy("NO-LEAD", "L1")
        )
        await project(r, run_id)
        lines = [f"{item},L1,{week(0)},{stock_}" for item, (stock_, _) in cases.items()]
        lines += [f"NO-DEMAND,L1,{week(0)},0,,,", f"NO-DEMAND-BUT-STOCK,L1,{week(0)},3,,,"]
        lines += [f"NO-LEAD,L1,{week(0)},70,,,", f"NOT-PLANNED,L1,{week(0)},4,,,", f"NOT-PLANNED,L2,{week(0)},0,,,"]
        whole = [line + "," * (7 - line.count(",")) for line in lines]  # only some say what is on order
        head = "sku,branch,day,qty,transit,allocated,blocked,ordered"
        await balances(r, ("\n".join([head, *whole]) + "\n").encode(), FULL)

        found = {row["item_code"]: row for row in await listed(r, run_id)}
        assert {item: found[item]["state"] for item in cases} == {item: state for item, (_, state) in cases.items()}
        others = {item: (row["state"], row["uncomputed"]) for item, row in found.items() if item not in cases}
        assert others == {
            "NO-DEMAND": ("healthy", None),
            "NO-DEMAND-BUT-STOCK": ("excess", None),
            "NOT-SENT": ("no_balance", None),
            "NO-LEAD": ("no_levels", "no_lead_time"),
            "NOT-PLANNED": ("no_levels", "not_in_run"),  # its location without stock is not listed
        }

        def of(item: str, *fields: str) -> tuple[Any, ...]:
            return tuple(found[item][field] for field in fields)

        stock_of = ("on_hand", "in_transit", "allocated", "available", "position", "coverage_days", "gap", "gap_days")
        assert of("ALLOCATED", *stock_of) == (50, None, 11, 39, 39, 19.5, 1, 0.5)
        assert of("TRANSIT-IS-NOT-STOCK", *stock_of) == (0, 90, None, 0, 90, 0, 0, 0)
        assert of("OVER-ORDER-UP-TO", *stock_of) == (61, None, None, 61, 61, 30.5, 1, 0.5)
        assert of("NO-DEMAND-BUT-STOCK", *stock_of) == (3, None, None, 3, 3, None, 3, None)
        assert of("NOT-SENT", *stock_of) == (None,) * 8
        assert of("NO-LEAD", *stock_of) == (70, None, None, 70, 70, None, None, None)
        planned = ("segment", "location_code", "daily_demand", "lead_time_days", "review_days", "reorder_point")
        assert of("ALLOCATED", *planned) == ("AX", "L1", 2, 14, 7, 40)
        assert of("NOT-PLANNED", *planned) == (None, "L1", None, None, None, None)

        total = await health(r, run_id)
        assert counts(total["total"]) == dict(Counter(row["state"] for row in found.values()))

    reviewing(tenants, scenario)


def test_groups_count_the_states_by_segment_and_by_location(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await run_with_locations(r)
        rows = [levels("A", "L1"), levels("B", "L1", "CZ"), levels("A", "L2"), levels("B", "L2", "CZ")]
        await store(r.storage, r.acme, run_id, *rows, policy("C", "L3", segment="CZ"))
        await project(r, run_id)
        day = week(0)
        snapshot = await balances(
            r, stock(("A", "L1", day, 0), ("B", "L1", day, 100), ("A", "L2", day, 50), ("B", "L2", day, 10))
        )

        by_segment = await health(r, run_id)
        assert [(group["code"], counts(group)) for group in by_segment["items"]] == [
            ("AX", {"out_of_stock": 1, "healthy": 1}),
            ("CZ", {"at_risk": 1, "excess": 1, "no_balance": 1}),
        ]
        assert [group["median_coverage_days"] for group in by_segment["items"]] == [12.5, 27.5]
        assert by_segment["total"]["median_coverage_days"] == 15  # of 0, 5, 25 and 50 days
        assert by_segment["next_cursor"] is None
        used = by_segment["balances"]
        assert (used["inventory_snapshot_id"], used["day"], used["bucket"]) == (str(snapshot.id), str(day), "week")
        assert used["old"] is True

        by_location = await health(r, run_id, "location")
        assert [(group["code"], counts(group)) for group in by_location["items"]] == [
            ("L1", {"out_of_stock": 1, "excess": 1}),
            ("L2", {"at_risk": 1, "healthy": 1}),
            ("L3", {"no_balance": 1}),
        ]
        assert by_location["items"][2]["median_coverage_days"] is None
        assert by_location["total"] == by_segment["total"]

        first = await health(r, run_id, "location", limit="1")
        rest = await health(r, run_id, "location", limit="2", cursor=first["next_cursor"])
        assert first["items"] + rest["items"] == by_location["items"] and rest["next_cursor"] is None
        assert first["total"] == rest["total"] == by_location["total"]

        only = await health(r, run_id, "location", segment="CZ")
        assert [(group["code"], counts(group)) for group in only["items"]] == [
            ("L2", {"at_risk": 1}),
            ("L1", {"excess": 1}),
            ("L3", {"no_balance": 1}),
        ]
        assert counts((await health(r, run_id, location_code="L2"))["total"]) == {"at_risk": 1, "healthy": 1}
        nothing = await health(r, run_id, segment="BY")
        assert (nothing["items"], counts(nothing["total"])) == ([], {})

    reviewing(tenants, scenario)


def test_item_locations_are_listed_the_worst_first_by_page(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await run_with_locations(r)
        day = week(0)
        # In days of demand: SLOW lacks 15 (of 1 a day), FAST 10 (of 10 a day), though FAST lacks more units.
        rows = [levels("SLOW", "L1", daily=1.0), levels("FAST", "L1", "CZ", daily=10.0), levels("OUT", "L2")]
        rows += [levels("TWIN", "L1"), levels("TWIN", "L2"), levels("OVER", "L1"), levels("IDLE", "L1", daily=0.0)]
        rows += [levels("GOOD", "L1"), levels("É'", "L1"), policy("NO-LEAD", "L1")]
        await store(r.storage, r.acme, run_id, *reversed(rows))
        await project(r, run_id)
        await balances(
            r,
            stock(
                *(("SLOW", "L1", day, 5), ("FAST", "L1", day, 100), ("OUT", "L2", day, 0), ("TWIN", "L2", day, 38)),
                *(("TWIN", "L1", day, 38), ("OVER", "L1", day, 900), ("IDLE", "L1", day, 1), ("GOOD", "L1", day, 50)),
                ("NO-LEAD", "L1", day, 5),
            ),
        )
        order = ["OUT", "SLOW", "FAST", "TWIN", "TWIN", "IDLE", "OVER", "É'", "NO-LEAD", "GOOD"]
        whole = await listed(r, run_id)
        assert names(whole) == order
        assert [row["location_code"] for row in whole[3:5]] == ["L1", "L2"]
        for limit in ("1", "3", "10"):
            assert await listed(r, run_id, limit=limit) == whole

        assert names(await listed(r, run_id, state="excess", limit="1")) == ["IDLE", "OVER"]
        assert names(await listed(r, run_id, state="at_risk", segment="AX")) == ["SLOW", "TWIN", "TWIN"]
        assert names(await listed(r, run_id, location_code="L2")) == ["OUT", "TWIN"]
        assert await listed(r, run_id, item_code="TWIN", limit="1") == whole[3:5]
        assert await listed(r, run_id, item_code="É'") == whole[7:8]
        assert await listed(r, run_id, item_code="twin") == []

    reviewing(tenants, scenario)


def test_newer_balances_replace_the_ones_before_but_not_in_a_list_being_read(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await run_with_locations(r)
        await store(r.storage, r.acme, run_id, levels("A", "L1"), levels("B", "L1"))
        await project(r, run_id)
        path = f"/forecast-runs/{run_id}/inventory-health/item-locations"
        old = await balances(r, stock(("A", "L1", week(0), 0), ("B", "L1", week(0), 0)))
        first = (await r.get(path, limit="1")).json()

        # Committed and with its rows there, but not listed: half a load is never read.
        newest = await committed(r.acme, stock(("A", "L1", week(1), 50), ("B", "L1", week(1), 50)))
        s = r.serving
        real = ClickHouse.execute

        async def stops(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            raise ClickHouseError(MEMORY_LIMIT, "stopped")

        ClickHouse.execute = stops  # type: ignore[method-assign, assignment]
        try:
            with pytest.raises(ClickHouseError):
                await ingestion.load_balances(r.storage, s.clickhouse, s.identities, r.acme, newest)
        finally:
            ClickHouse.execute = real  # type: ignore[method-assign]
        assert (await health(r, run_id))["balances"]["inventory_snapshot_id"] == str(old.id)

        await ingestion.load_balances(r.storage, s.clickhouse, s.identities, r.acme, newest)
        assert {row["state"] for row in await listed(r, run_id)} == {"healthy"}
        second = (await r.get(path, limit="1", cursor=first["next_cursor"])).json()
        assert second["balances"] == first["balances"]
        assert [row["state"] for row in first["items"] + second["items"]] == ["out_of_stock"] * 2

        # Retention unlists the old balances and deletes them while a page of them is read, then before one is.
        await provision_retention(s.clickhouse, s.admin, s.identities)
        retention = await s.identities.retention(s.clickhouse.database)
        read = health_reads.item_locations

        async def overtaken(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            for table in ("inventory_balance_snapshots", "inventory_balances"):
                await s.clickhouse.execute(
                    retention,
                    f"DELETE FROM {table} WHERE tenant_id = {{t:UUID}} AND snapshot_id = {{s:UUID}}",  # noqa: S608
                    {"t": r.acme.tenant_id, "s": args[3]},
                )
            return await read(*args, **kwargs)

        with monkeypatch.context() as during:
            during.setattr(health_reads, "item_locations", overtaken)
            gone = await r.get(path, limit="1", cursor=first["next_cursor"])
            assert (gone.status_code, gone.json()["code"]) == (400, "invalid_cursor")
        again = await r.get(path, limit="1", cursor=first["next_cursor"])
        assert (again.status_code, again.json()["code"]) == (400, "invalid_cursor")
        assert (await r.get(path)).status_code == 200
        with monkeypatch.context() as during:  # the newest themselves, replaced as they are read
            during.setattr(health_reads, "item_locations", overtaken)
            busy = await r.get(path)
            assert (busy.status_code, busy.json()["code"]) == (503, "serving_busy")

    reviewing(tenants, scenario)


def test_a_run_without_locations_takes_the_stock_of_all_of_them(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run(project=False)
        await store(r.storage, r.acme, run_id, levels("A", None), levels("B", None))
        await project(r, run_id)
        await balances(r, stock(("A", "L1", week(0), 30), ("A", "L2", week(0), 20), ("B", "L1", week(0), 9)))
        found = await listed(r, run_id)
        shown = [(row["item_code"], row["location_code"], row["on_hand"], row["state"]) for row in found]
        assert shown == [("B", None, 9, "at_risk"), ("A", None, 50, "healthy")]
        assert counts((await health(r, run_id))["total"]) == {"at_risk": 1, "healthy": 1}
        path = f"/forecast-runs/{run_id}/inventory-health"
        for answer in (await r.get(path, by="location"), await r.get(f"{path}/item-locations", location_code="L1")):
            assert (answer.status_code, answer.json()["code"]) == (422, "unknown_grouping")

    reviewing(tenants, scenario)


def test_health_that_cannot_be_read_says_why(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(r: Review) -> None:
        bare, waiting, run_id = await r.run(), await r.run(project=False), await r.run(project=False)
        await store(r.storage, r.acme, run_id, levels("A", None))
        await project(r, run_id)
        paths = ("inventory-health?by=segment", "inventory-health/item-locations")

        async def refused(run: uuid.UUID, tenant: TenantContext | None = None, **params: str) -> set[tuple[int, str]]:
            found = set()
            for path in paths:
                name, _, query = path.partition("?")
                asked = dict([query.split("=")]) if query else {}
                answer = await r.get(f"/forecast-runs/{run}/{name}", tenant, **asked, **params)
                found.add((answer.status_code, answer.json()["code"]))
            return found

        assert await refused(run_id) == {(409, "inventory_balances_missing")}
        await balances(r, stock(("A", "L1", week(0), 9)))
        assert await refused(bare) == {(409, "run_without_inventory_policies")}
        assert await refused(waiting) == {(409, "run_not_projected")}
        assert await refused(uuid.uuid4()) == {(404, "run_not_found")}
        assert await refused(run_id, cursor="x") == {(400, "invalid_cursor")}

        globex = await new_tenant(r.tenants, "globex")
        s = r.serving
        await provision_tenant(s.clickhouse, s.admin, s.identities, globex.tenant_id)
        assert await refused(run_id, globex) == {(404, "run_not_found")}

        key = query_digest("inventory-health-item-locations", str(run_id), "", "", "", "")
        for off in ("nan", "x"):
            cursor = encode_cursor(key, [uuid.uuid4(), 1, off, "A", "", ""])
            answer = await r.get(f"/forecast-runs/{run_id}/inventory-health/item-locations", cursor=cursor)
            assert (answer.status_code, answer.json()["code"]) == (400, "invalid_cursor")

        async def no_memory(*_: Any) -> Any:  # noqa: ANN401
            raise ClickHouseError(MEMORY_LIMIT, "MEMORY_LIMIT_EXCEEDED")

        monkeypatch.setattr(health_reads, "query_serving", no_memory)
        monkeypatch.setattr(serving_reads, "has_policies", _yes)
        monkeypatch.setattr(health_reads, "balances", _some_balances)
        assert await refused(run_id) == {(503, "serving_busy")}

    reviewing(tenants, scenario)


async def _yes(*_: Any) -> bool:  # noqa: ANN401
    return True


async def _some_balances(*_: Any) -> Balances:  # noqa: ANN401
    return Balances(uuid.uuid4(), date(2026, 1, 5), "week", datetime(2026, 1, 5, tzinfo=UTC))
