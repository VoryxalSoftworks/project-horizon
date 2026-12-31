"""Transfers in a supply network (issues #127 and #576), through the API, the worker and the stores: the shop of
`test_recommendations.py`, whose locations supply each other here. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import json
import uuid
from datetime import date, timedelta
from math import ceil
from typing import Any

import asyncpg
import pyarrow.csv as pacsv
import pytest
from alembic import command
from local_database import connect_as
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_forecast_exports import downloaded
from test_master_data_commit import committed as committed_master
from test_migrations import alembic_config
from test_placeholders import item, load
from test_recommendations import (  # noqa: F401 - the fixtures
    BALANCE,
    ITEMS,
    TODAY,
    Run,
    Shop,
    built,
    shop,
    working,
)
from test_replenishment_automatic import Clockwork
from test_upload_routes import until

from horizon.core.db_roles import ADMIN
from horizon.core.permissions import APPROVER, DEMAND_PLANNER, TENANT_ADMIN, VIEWER
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory.domain.automatic import URGENT_TOPIC
from horizon.modules.inventory.infrastructure import recommendations_table

pytestmark = [pytest.mark.integration, pytest.mark.slow]

NETWORK = "/inventory/supply-network"
STORES = ("L1", "L2")
EMPTY = {("I1", place): "0,,,,0" for place in STORES}
SOURCES = ingestion.ColumnMapping(
    dataset="item_locations",
    columns={"item_code": "sku", "location_code": "site", "lot_multiple": "lot", "source_location_code": "from"},
)
CONVERSIONS = ingestion.ColumnMapping(
    dataset="unit_conversions",
    columns={"item_code": "sku", "from_uom": "of", "to_uom": "into", "factor": "times"},
)
LEAD, REVIEW = 14, 7  # of the stores, as `levels` says
HUB_LEAD = 10


@pytest.fixture
def linked(shop: Run) -> Run:  # noqa: F811 - the fixture
    """The shop without a network, with a centre, HUB, that sells nothing and so is not in the run."""

    async def empty(s: Shop) -> None:
        await s.grid.admin.execute(
            "TRUNCATE inventory.supply_networks, inventory.supply_network_locations, inventory.policies, "
            "catalog.item_locations, catalog.unit_conversions"
        )
        await load(s.grid.acme, "items", *(item(code) for code in ITEMS))  # each in UN
        hub = {"location_code": "HUB", "name": "Centre", "location_type": "dc"}
        assert (await s.ask("POST", "/locations", TENANT_ADMIN, json=hub)).status_code in (201, 409)
        times = {"item_code": "I1", "location_code": "HUB", "lead_time_days": HUB_LEAD, "review_days": REVIEW}
        assert (await s.ask("PUT", "/inventory/policies", json={"policies": [times]})).status_code == 200

    shop(empty)
    return shop


async def save(s: Shop, *locations: dict[str, Any], base: int = 0) -> dict[str, Any]:
    saved = await s.ask("PUT", NETWORK, json={"base_version": base, "locations": list(locations)})
    assert saved.status_code == 200, saved.text
    found: dict[str, Any] = saved.json()
    return found


def below(source: str, *stores: str, **more: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    return [
        {"location_code": source, **more},
        *({"location_code": store, "source_location_code": source} for store in stores),
    ]


async def transfers(s: Shop, state: str = "proposed", **params: Any) -> dict[str, dict[str, Any]]:  # noqa: ANN401
    return {row["location_code"]: row for row in await s.listed(state, kind="transfer", **params)}


async def convert(s: Shop, *lines: str) -> None:
    """The whole file of conversions: item, unit, other unit, factor."""
    await committed_master(s.grid.acme, "\n".join(["sku,of,into,times", *lines, ""]).encode(), CONVERSIONS)


async def unconverted(s: Shop, made: dict[str, Any], **more: Any) -> list[tuple[str, str | None, str]]:  # noqa: ANN401
    found = await s.ask("GET", f"/replenishment-calculations/{made['id']}/unconverted-items", VIEWER, **more)
    assert found.status_code == 200, found.text
    return [(row["item_code"], row["uom"], row["unit"]) for row in found.json()["items"]]


def asks(s: Shop, place: str, days: int) -> int:
    """What an empty store asks for until so many days from now, in whole units."""
    over_both = s.demand("I1", place, TODAY, LEAD + REVIEW)
    safety = 18 * min(over_both / 42, 3)  # as in `test_recommendations.py`
    position = -s.demand("I1", place, BALANCE, 2)
    return ceil(round(s.demand("I1", place, TODAY, days + LEAD + REVIEW) + safety - position, 6))


# ---- the network ------------------------------------------------------------------------------------------- #


def test_each_save_is_a_version(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        never = (await s.ask("GET", NETWORK, VIEWER)).json()
        assert never == {"version": 0, "created_at": None, "created_by": None, "locations": []}
        limit = {"quantity": 500.0, "days": 7, "unit": "KG"}
        first = await save(s, *below("HUB", *STORES, shipping_limit=limit))
        assert first["version"] == 1
        assert [one["location_code"] for one in first["locations"]] == ["HUB", "L1", "L2"]
        assert first["locations"][0]["shipping_limit"] == limit
        assert (await save(s, *reversed(first["locations"]), base=1))["version"] == 1  # it says the same
        second = await save(s, *below("HUB", "L1", sells_directly=False), base=1)
        assert second["version"] == 2
        assert (await s.ask("GET", NETWORK, VIEWER)).json() == second
        assert (await s.ask("GET", f"{NETWORK}/versions/1", VIEWER)).json() == first
        listed = (await s.ask("GET", f"{NETWORK}/versions", VIEWER)).json()["items"]
        assert [(one["version"], one["locations"]) for one in listed] == [(2, 2), (1, 3)]
        gone = await s.ask("GET", f"{NETWORK}/versions/3", VIEWER)
        assert (gone.status_code, gone.json()["code"]) == (404, "supply_network_not_found")
        assert (await save(s, base=2))["locations"] == []  # and without a network again

    linked(scenario)


def test_a_save_from_an_old_version_is_refused(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        def ask(*stores: str) -> Any:  # noqa: ANN401
            return s.ask("PUT", NETWORK, json={"base_version": 0, "locations": below("HUB", *stores)})

        both = await asyncio.gather(ask("L1"), ask("L2"))
        assert sorted(one.status_code for one in both) == [200, 409]
        (refused,) = [one for one in both if one.status_code == 409]
        assert refused.json()["code"] == "supply_network_conflict"
        assert (await s.ask("GET", NETWORK, VIEWER)).json()["version"] == 1

    linked(scenario)


def test_unknown_locations_are_refused(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        for locations, code in (
            (below("HUB", "NOWHERE"), "unknown_item_locations"),
            ([{"location_code": "L1", "source_location_code": "L1"}], "invalid_supply_network"),
            ([{"location_code": "L1", "source_location_code": "HUB"}], "invalid_supply_network"),
        ):
            refused = await s.ask("PUT", NETWORK, json={"base_version": 0, "locations": locations})
            assert (refused.status_code, refused.json()["code"]) == (422, code)
        assert (await s.ask("GET", NETWORK, VIEWER)).json()["version"] == 0

    linked(scenario)


def test_only_a_supply_planner_saves_it_and_it_is_audited(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        body = {"base_version": 0, "locations": below("HUB", "L1")}
        for role in (VIEWER, DEMAND_PLANNER, APPROVER):
            assert (await s.ask("PUT", NETWORK, role, json=body)).status_code == 403
        before = len(await s.events("1"))
        await save(s, *body["locations"])  # type: ignore[misc]
        assert (await s.events("1"))[before:] == [("supply_network.changed", {"version": 1, "locations": 2})]
        # The versions of one tenant are no other's.
        assert (await s.ask("GET", NETWORK, tenant=s.grid.other)).json()["version"] == 0
        assert (await s.ask("GET", f"{NETWORK}/versions/1", tenant=s.grid.other)).status_code == 404

    linked(scenario)


# ---- transfers --------------------------------------------------------------------------------------------- #


def test_transfers_and_the_purchase_of_their_centre(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        stock = {**EMPTY, ("I1", "HUB"): "30,,,,0"}
        await s.stock(stock)
        alone = await s.calculated()
        assert (alone["proposed"], alone["transfers"], alone["network_version"]) == (2, 0, None)

        await save(s, *below("HUB", *STORES))
        made = await s.calculated()
        assert (made["proposed"], made["network_version"]) == (1, 1)
        found = await transfers(s)
        assert made["transfers"] == len(found) > 0
        assert sum(row["quantity"] for row in found.values()) == 30
        for place, row in found.items():
            assert (row["kind"], row["source_location_code"], row["limited_by"]) == ("transfer", "HUB", "source_stock")
            assert row["requested_quantity"] == asks(s, place, 0) > row["quantity"] == row["suggested_quantity"]
            assert row["expected_receipt"] == str(TODAY + timedelta(days=LEAD))
        (bought,) = await s.listed()  # purchases, without asking for a kind
        assert (bought["kind"], bought["location_code"], bought["source_location_code"]) == ("purchase", "HUB", None)
        until_next = HUB_LEAD + REVIEW
        safety = sum((18 * min(s.demand("I1", place, TODAY, 21) / 42, 3)) ** 2 for place in STORES) * until_next / 21
        lacks = sum(asks(s, place, until_next) for place in STORES) + safety**0.5 - 30
        assert bought["need"] == pytest.approx(lacks, abs=1e-3)
        assert bought["quantity"] == ceil(lacks)
        assert await s.listed(kind="transfer", source_location_code="L0") == []
        assert set(await transfers(s, source_location_code="HUB")) == set(found)

    linked(scenario)


def test_an_item_with_another_source(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await save(s, *below("HUB", *STORES))
        await s.stock({**EMPTY, ("I2", "L1"): "0,,,,0", ("I1", "HUB"): "100000,,,,0"})
        body = "sku,site,lot,from\nI1,L1,,L1\nI1,L2,6,\nI2,L1,,ELSEWHERE\n"
        await committed_master(s.grid.acme, body.encode(), SOURCES)
        made = await s.calculated()
        (moved,) = (await transfers(s)).values()
        assert (moved["location_code"], moved["quantity"] % 6, moved["limited_by"]) == ("L2", 0, None)
        (bought,) = await s.listed()  # at the store, and the centre has plenty
        assert (bought["item_code"], bought["location_code"]) == ("I1", "L1")
        assert made["skipped"]["source_not_in_network"] == 1

    linked(scenario)


def test_capacity_counts_what_was_accepted_before(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        limit = {"quantity": 50, "days": 7}
        await save(s, *below("HUB", *STORES, shipping_limit=limit))
        await s.stock({**EMPTY, ("I1", "HUB"): "100000,,,,0"})
        first = await s.calculated()
        found = await transfers(s)
        assert sum(row["quantity"] for row in found.values()) == 50
        assert first["transfers"] + first["skipped"].get("over_capacity", 0) == 2
        assert "source_capacity" in {row["limited_by"] for row in found.values()}
        row = next(iter(found.values()))
        accepted = await s.decide("accept", row)
        assert accepted.status_code == 200, accepted.text
        await decided_on(s, TODAY)

        await s.calculated()
        assert sum(one["quantity"] for one in (await transfers(s)).values()) == 50 - row["quantity"]
        await decided_on(s, TODAY - timedelta(days=7))  # no longer in the seven days
        await s.calculated()
        assert sum(one["quantity"] for one in (await transfers(s)).values()) == 50

    linked(scenario)


async def decided_on(s: Shop, day: date) -> None:
    await s.grid.admin.execute(
        "UPDATE inventory.recommendations SET decided_at = $1::date + interval '12 hours', revision = revision + 1 "
        "WHERE state = 'accepted'",
        day,
    )


def test_a_released_transfer_leaves_its_source(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await save(s, *below("HUB", *STORES))
        stock = {**EMPTY, ("I1", "L2"): "100000,,,,0", ("I1", "HUB"): "1000,,,,0"}
        await s.stock(stock)
        await s.calculated()
        (row,) = (await transfers(s)).values()
        needs = row["quantity"]
        raised = {"revision": 1, "quantity": needs + 1}
        refused = await s.ask("PUT", f"/recommendations/{row['id']}/quantity", json=raised)
        assert (refused.status_code, refused.json()["code"]) == (422, "invalid_order_quantity")
        lowered = await s.ask("PUT", f"/recommendations/{row['id']}/quantity", json={**raised, "quantity": needs - 1})
        assert lowered.status_code == 200, lowered.text
        assert (await s.decide("accept", lowered.json())).status_code == 200

        # A release has one kind, and a purchase release leaves the transfer where it is.
        assert (await s.release()).json()["code"] == "nothing_to_release"
        named = {"recommendations": [{"id": row["id"], "revision": 3}]}
        assert (await s.ask("POST", "/purchase-releases", json=named)).status_code == 404
        made = await s.ask("POST", "/transfer-releases", json=named)
        assert made.status_code == 201, made.text
        id_ = made.json()["id"]
        assert [action for action, _ in await s.events(id_)] == ["transfer_release.created"]
        (line,) = (await s.ask("GET", f"/transfer-releases/{id_}/lines", VIEWER)).json()["items"]
        assert (line["source_location_code"], line["location_code"], line["quantity"]) == ("HUB", "L1", needs - 1)
        assert (await s.ask("GET", f"/transfer-releases/{id_}", VIEWER)).status_code == 200
        assert [one["id"] for one in (await s.ask("GET", "/transfer-releases", VIEWER)).json()["items"]] == [id_]
        for path in ("", "/lines"):
            assert (await s.ask("GET", f"/purchase-releases/{id_}{path}", VIEWER)).status_code == 404
        assert (await s.ask("GET", "/purchase-releases", VIEWER)).json()["items"] == []
        assert (await s.ask("GET", f"/transfer-releases/{id_}", tenant=s.grid.other)).status_code == 404

        # The centre's balance of that day still has it, and so it is not there for another store.
        await s.stock({**stock, ("I1", "L2"): "0,,,,0"})
        await released_on(s, TODAY)
        await s.calculated()
        (other,) = [one for one in (await transfers(s)).values() if one["location_code"] == "L2"]
        assert other["quantity"] == min(asks(s, "L2", 0), 1000 - (needs - 1))
        promised = await position_of_hub(s)
        later = TODAY + timedelta(days=1)
        await s.stock({**stock, ("I1", "HUB"): f"{1000 - (needs - 1)},,,,0"}, later)
        await s.calculated(later)
        assert await position_of_hub(s) == promised  # its own balance says so now

    linked(scenario)


async def released_on(s: Shop, day: date) -> None:
    admin = s.grid.admin
    await admin.execute("SET session_replication_role = replica")  # a released one never changes
    await admin.execute(
        "UPDATE inventory.recommendations SET released_on = $1, counts_until = $2 WHERE state = 'exported'",
        *(day, day + timedelta(days=LEAD)),
    )
    await admin.execute("SET session_replication_role = origin")


async def position_of_hub(s: Shop) -> float:
    (row,) = await s.listed(location_code="HUB")
    found: float = row["position"]
    return found


def test_what_was_promised_counts_after_the_network_is_gone(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await save(s, {"location_code": "L0"}, {"location_code": "L1", "source_location_code": "L0"})
        # The centre has half of what its own customers need until its next order, so it buys with and without L1.
        held = ceil(s.demand("I1", "L0", BALANCE, 2) + s.demand("I1", "L0", TODAY, LEAD + REVIEW) / 2)
        await s.stock({("I1", "L1"): "0,,,,0", ("I1", "L0"): f"{held},,,,0"})
        await s.calculated()
        (row,) = (await transfers(s)).values()
        (centre,) = await s.listed(location_code="L0")
        assert (await s.decide("accept", row)).status_code == 200
        await save(s, base=1)
        await s.calculated()
        (after,) = await s.listed(location_code="L0")
        assert after["position"] == pytest.approx(centre["position"] - row["quantity"])

    linked(scenario)


def test_a_transfer_accepted_meanwhile_is_not_promised_twice(linked: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    """One store's transfer is accepted from the calculation before, while the next one shares the same stock."""

    async def scenario(s: Shop) -> None:
        await save(s, *below("HUB", *STORES))
        await s.stock({**EMPTY, ("I1", "HUB"): "30,,,,0"})
        await s.calculated()
        found = await transfers(s)
        row = max(found.values(), key=lambda one: one["quantity"])
        made = await meanwhile(s, monkeypatch, row)
        assert (made["transfers"], await transfers(s)) == (0, {})
        assert made["skipped"]["ordered_recently"] == 1
        # The next one shares what is left.
        await s.calculated()
        assert sum(one["quantity"] for one in (await transfers(s)).values()) == 30 - row["quantity"]

    linked(scenario)


@pytest.mark.parametrize("of", ["centre", "route"])
def test_a_limit_holds_for_what_is_accepted_meanwhile(linked: Run, monkeypatch: pytest.MonkeyPatch, of: str) -> None:
    async def scenario(s: Shop) -> None:
        limit = {"quantity": 60, "days": 7}
        centre, store = below("HUB", "L1")
        await save(
            s,
            *({**centre, "shipping_limit": limit}, store)
            if of == "centre"
            else (centre, {**store, "supply_limit": limit}),
        )
        # Another item, so the stock of the first one is not what is short.
        times = {"item_code": "I2", "location_code": "HUB", "lead_time_days": HUB_LEAD}
        assert (await s.ask("PUT", "/inventory/policies", json={"policies": [times]})).status_code == 200
        plenty = {("I1", "HUB"): "100000,,,,0", ("I2", "HUB"): "100000,,,,0"}
        await s.stock({("I1", "L1"): "0,,,,0", **plenty})
        await s.calculated()
        (row,) = (await transfers(s)).values()
        await s.stock({("I2", "L1"): "0,,,,0", **plenty})
        made = await meanwhile(s, monkeypatch, row)
        assert (made["transfers"], made["skipped"]["over_capacity"]) == (0, 1)

    linked(scenario)


PLENTY = {("I1", "HUB"): "100000,,,,0", ("I2", "HUB"): "100000,,,,0"}


async def also_from_the_hub(s: Shop) -> None:
    """The time of the second item at HUB, as `linked` has it of the first."""
    times = {"item_code": "I2", "location_code": "HUB", "lead_time_days": HUB_LEAD}
    assert (await s.ask("PUT", "/inventory/policies", json={"policies": [times]})).status_code == 200


def test_a_route_limit_in_kg_counts_what_was_accepted_before(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await convert(s, "I1,UN,KG,2.5", "I2,KG,UN,2")
        await also_from_the_hub(s)
        centre, store = below("HUB", "L1")
        await save(s, centre, {**store, "supply_limit": {"quantity": 1000, "days": 7, "unit": "KG"}})
        await s.stock({("I1", "L1"): "0,,,,0", **PLENTY})
        await s.calculated()
        (row,) = (await transfers(s)).values()
        assert (await s.decide("accept", row)).status_code == 200
        await decided_on(s, TODAY)

        moved = row["quantity"] * 2.5
        tight = {"quantity": moved + 10, "days": 7, "unit": "KG"}
        await save(s, centre, {**store, "supply_limit": tight}, base=1)
        await s.stock({("I2", "L1"): "0,,,,0", **PLENTY})
        await s.calculated()
        (left,) = (await transfers(s)).values()
        assert (left["item_code"], left["quantity"], left["limited_by"]) == ("I2", 20, "route_capacity")

    linked(scenario)


def test_a_limit_in_kg_counts_what_was_accepted_before(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await convert(s, "I1,UN,KG,2.5", "I2,KG,UN,2")
        await save(s, *below("HUB", *STORES, shipping_limit={"quantity": 50, "days": 7, "unit": "KG"}))
        await s.stock({**EMPTY, **PLENTY})
        await s.calculated()
        found = await transfers(s)
        assert sum(row["quantity"] for row in found.values()) == 20
        row = next(iter(found.values()))
        assert (await s.decide("accept", row)).status_code == 200
        await decided_on(s, TODAY)

        await also_from_the_hub(s)
        await s.stock({("I2", "L1"): "0,,,,0", ("I2", "L2"): "0,,,,0", **PLENTY})
        made = await s.calculated()
        left = 50 - row["quantity"] * 2.5
        found = await transfers(s)
        assert {one["item_code"] for one in found.values()} <= {"I2"}
        assert sum(one["quantity"] for one in found.values()) == left * 2  # half a kilo each
        assert await unconverted(s, made) == []

    linked(scenario)


def test_a_limit_without_a_unit_counts_as_before(linked: Run) -> None:
    """One saved before there were units: the items' own units are added up, whatever conversions say."""

    async def scenario(s: Shop) -> None:
        await convert(s, "I1,UN,KG,2.5")
        saved = await save(s, *below("HUB", *STORES, shipping_limit={"quantity": 50, "days": 7}))
        assert saved["locations"][0]["shipping_limit"] == {"quantity": 50, "days": 7, "unit": None}
        await s.stock({**EMPTY, **PLENTY})
        made = await s.calculated()
        assert sum(row["quantity"] for row in (await transfers(s)).values()) == 50
        assert await unconverted(s, made) == []

    linked(scenario)


@pytest.mark.parametrize("of", ["centre", "route"])
def test_a_limit_in_kg_holds_for_what_is_accepted_meanwhile(
    linked: Run, monkeypatch: pytest.MonkeyPatch, of: str
) -> None:
    """30 of the first item are the whole 60 kg. Counted as 30 kilos, some of the second one would still fit."""

    async def scenario(s: Shop) -> None:
        limit = {"quantity": 60, "days": 7, "unit": "KG"}
        centre, store = below("HUB", "L1")
        await save(
            s,
            *({**centre, "shipping_limit": limit}, store)
            if of == "centre"
            else (centre, {**store, "supply_limit": limit}),
        )
        await convert(s, "I1,UN,KG,2", "I2,UN,KG,0.5")
        await also_from_the_hub(s)
        await s.stock({("I1", "L1"): "0,,,,0", **PLENTY})
        await s.calculated()
        (row,) = (await transfers(s)).values()
        assert row["quantity"] == 30
        await s.stock({("I2", "L1"): "0,,,,0", **PLENTY})
        made = await meanwhile(s, monkeypatch, row)
        assert (made["transfers"], made["skipped"]["over_capacity"]) == (0, 1)

    linked(scenario)


def test_an_item_without_a_conversion_is_named_and_gets_no_transfer(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await convert(s, "I1,UN,KG,2.5")
        await also_from_the_hub(s)
        await save(s, *below("HUB", *STORES, shipping_limit={"quantity": 50, "days": 7, "unit": "KG"}))
        await s.stock({**EMPTY, ("I2", "L1"): "0,,,,0", ("I2", "L2"): "0,,,,0", **PLENTY})
        made = await s.calculated()
        found = await s.listed(kind="transfer")
        assert {row["item_code"] for row in found} == {"I1"}
        assert sum(row["quantity"] for row in found) == 20
        assert made["skipped"]["no_unit_conversion"] == 2
        assert await unconverted(s, made) == [("I2", "UN", "KG")]

        await convert(s, "I1,UN,KG,2.5", "I2,UN,KG,0.5")
        again = await s.calculated()
        assert "no_unit_conversion" not in again["skipped"]
        assert (await unconverted(s, again), await unconverted(s, made)) == ([], [("I2", "UN", "KG")])
        await s.calculated()
        assert await unconverted(s, made) == []  # it goes with the proposals of its calculation

    linked(scenario)


def test_an_accepted_transfer_without_a_conversion_closes_its_limit(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await also_from_the_hub(s)
        await save(s, *below("HUB", *STORES))
        await s.stock({("I1", "L1"): "0,,,,0", **PLENTY})
        await s.calculated()
        (row,) = (await transfers(s)).values()
        assert (await s.decide("accept", row)).status_code == 200
        await decided_on(s, TODAY)

        await convert(s, "I2,UN,KG,0.5")
        await save(s, *below("HUB", *STORES, shipping_limit={"quantity": 100000, "days": 7, "unit": "KG"}), base=1)
        await s.stock({("I2", "L2"): "0,,,,0", **PLENTY})
        made = await s.calculated()
        assert (made["transfers"], made["skipped"]["limit_not_countable"]) == (0, 1)
        assert await unconverted(s, made) == [("I1", "UN", "KG")]
        await convert(s, "I1,UN,KG,2", "I2,UN,KG,0.5")
        assert (await s.calculated())["transfers"] == 1

    linked(scenario)


def test_one_accepted_meanwhile_without_a_conversion_closes_its_limit(
    linked: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(s: Shop) -> None:
        await also_from_the_hub(s)
        await save(s, *below("HUB", "L1"))
        await s.stock({("I1", "L1"): "0,,,,0", **PLENTY})
        await s.calculated()
        (row,) = (await transfers(s)).values()
        await convert(s, "I2,UN,KG,0.5")
        await save(s, *below("HUB", "L1", shipping_limit={"quantity": 100000, "days": 7, "unit": "KG"}), base=1)
        await s.stock({("I2", "L1"): "0,,,,0", **PLENTY})
        made = await meanwhile(s, monkeypatch, row)
        assert (made["transfers"], made["skipped"]["limit_not_countable"]) == (0, 1)
        assert await unconverted(s, made) == [("I1", "UN", "KG")]

    linked(scenario)


def test_a_placeholder_item_has_no_known_unit(linked: Run) -> None:
    """Its UN is made up, so it does not count as one, not even in a limit in UN."""

    async def scenario(s: Shop) -> None:
        await s.grid.admin.execute("UPDATE catalog.items SET placeholder = true WHERE item_code = 'I1'")
        await save(s, *below("HUB", *STORES, shipping_limit={"quantity": 50, "days": 7, "unit": "UN"}))
        await s.stock({**EMPTY, **PLENTY})
        made = await s.calculated()
        assert (made["transfers"], made["skipped"]["no_unit_conversion"]) == (0, 2)
        assert await unconverted(s, made) == [("I1", None, "UN")]

    linked(scenario)


def test_another_tenant_does_not_read_the_unconverted_items(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await save(s, *below("HUB", *STORES, shipping_limit={"quantity": 50, "days": 7, "unit": "KG"}))
        await s.stock({**EMPTY, **PLENTY})
        made = await s.calculated()
        assert await unconverted(s, made) == [("I1", "UN", "KG")]
        path = f"/replenishment-calculations/{made['id']}/unconverted-items"
        assert (await s.ask("GET", path, tenant=s.grid.other)).status_code == 404
        async with s.grid.work.transaction(s.grid.other) as connection:  # and the database does not give them
            seen = await connection.execute(text("SELECT count(*) FROM inventory.unconverted_items"))
            assert seen.scalar_one() == 0
            with pytest.raises(DBAPIError, match="row-level security"):
                await recommendations_table.insert_unconverted(
                    connection, s.grid.acme.tenant_id, uuid.UUID(made["id"]), [("I9", "KG", None)]
                )

    linked(scenario)


def test_the_unconverted_items_are_read_by_page(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        centre, first, second = below("HUB", *STORES, shipping_limit={"quantity": 50, "days": 7, "unit": "KG"})
        await save(s, centre, {**first, "supply_limit": {"quantity": 5, "days": 7, "unit": "PAL"}}, second)
        await s.stock({**EMPTY, **PLENTY})
        path = f"/replenishment-calculations/{(await s.calculated())['id']}/unconverted-items"
        one = (await s.ask("GET", path, VIEWER, params={"limit": 1})).json()
        two = (await s.ask("GET", path, VIEWER, params={"limit": 1, "cursor": one["next_cursor"]})).json()
        assert [row["unit"] for page in (one, two) for row in page["items"]] == ["KG", "PAL"]
        assert two["next_cursor"] is None

    linked(scenario)


def test_a_unit_is_written_as_in_a_file(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        for unit in ("", " KG", "KG ", "K\x00G", "K" * 65):
            locations = below("HUB", "L1", shipping_limit={"quantity": 5, "days": 7, "unit": unit})
            refused = await s.ask("PUT", NETWORK, json={"base_version": 0, "locations": locations})
            assert refused.status_code == 422, unit

    linked(scenario)


async def meanwhile(s: Shop, monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> dict[str, Any]:
    """A calculation during which `row` is accepted, after what is ordered and promised was read."""
    read = recommendations_table.promised

    async def then_accepted(*args: Any) -> Any:  # noqa: ANN401
        found = await read(*args)
        if row["id"] in {one["id"] for one in (await transfers(s)).values()}:
            assert (await s.decide("accept", row)).status_code == 200
        return found

    with monkeypatch.context() as patched:
        patched.setattr(recommendations_table, "promised", then_accepted)
        return await s.calculated()


def test_a_cut_transfer_is_proposed_again(linked: Run) -> None:
    """A store above its reorder point waits a review period after a whole transfer, and not after one that was cut."""

    async def scenario(s: Shop) -> None:
        await save(s, *below("HUB", *STORES))
        over_both = s.demand("I1", "L1", TODAY, LEAD + REVIEW)
        safety = 18 * min(over_both / 42, 3)
        above = ceil(s.demand("I1", "L1", TODAY, LEAD) + safety + s.demand("I1", "L1", BALANCE, 2)) + 1
        for held, again in ((2, 1), (100_000, 0)):
            await s.stock({("I1", "L1"): f"{above},,,,0", ("I1", "HUB"): f"{held},,,,0"})
            await s.calculated()
            (row,) = (await transfers(s)).values()
            assert not row["below_reorder_point"]
            assert row["limited_by"] == ("source_stock" if again else None)
            taken = await s.ask("PUT", f"/recommendations/{row['id']}/quantity", json={"revision": 1, "quantity": 1})
            assert (await s.decide("accept", taken.json())).status_code == 200
            await decided_on(s, TODAY)
            await s.stock({("I1", "L1"): f"{above},,,,0", ("I1", "HUB"): "100000,,,,0"})
            made = await s.calculated()
            assert made["transfers"] == again
            assert made["skipped"].get("ordered_recently", 0) == 1 - again
            await s.grid.admin.execute("DELETE FROM inventory.recommendations")

    linked(scenario)


# ---- calculations that start by themselves (#553) ---------------------------------------------------------- #


async def told(s: Shop) -> list[str]:
    """The calculations whose urgent purchases were told."""
    rows = await s.grid.admin.fetch("SELECT payload FROM core.outbox WHERE topic = $1", URGENT_TOPIC)
    return [json.loads(row["payload"])["calculation_id"] for row in rows]


def test_urgent_transfers_are_not_told_as_purchases(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await s.grid.admin.execute("DELETE FROM core.outbox")
        await save(s, *below("HUB", *STORES))
        await s.stock({**EMPTY, ("I1", "HUB"): "100000,,,,0"})
        made = await s.calculated()
        assert (made["proposed"], made["transfers"]) == (0, 2)
        assert all(row["below_reorder_point"] for row in (await transfers(s)).values())
        assert await told(s) == []

    linked(scenario)


def test_an_urgent_purchase_is_new_where_there_was_a_transfer(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await s.grid.admin.execute("DELETE FROM core.outbox")
        await save(s, *below("HUB", *STORES))
        await s.stock({**EMPTY, ("I1", "HUB"): "100000,,,,0"})
        moved = await s.calculated()
        await save(s, base=1)  # without a network the stores buy
        bought = await s.calculated()
        assert (bought["proposed"], bought["transfers"]) == (2, 0)
        assert [one for one in await told(s) if one != moved["id"]] == [bought["id"]]

    linked(scenario)


def test_one_that_starts_by_itself_proposes_transfers_and_waits_for_who_decides_on_them(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await s.grid.admin.execute(
            "DELETE FROM core.outbox; DELETE FROM core.consumed_events; DELETE FROM inventory.replenishment_automation"
        )
        clockwork = Clockwork(s)
        await save(s, *below("HUB", *STORES))
        stock = {**EMPTY, ("I1", "HUB"): "30,,,,0"}
        await clockwork.stock(stock)
        await clockwork.pass_(11)
        assert await clockwork.look() is None
        made = await clockwork.finish()
        found = await transfers(s)
        assert (made["proposed"], made["network_version"], made["transfers"]) == (1, 1, len(found))
        assert sum(row["quantity"] for row in found.values()) == 30

        async def held_back() -> bool:
            """Whether the next look waits longer than for the events, which are over."""
            at = await clockwork.look()
            await s.grid.admin.execute("UPDATE inventory.replenishment_automation SET decided_at = NULL")
            return at is not None and at - await clockwork.now() > timedelta(minutes=17)

        await clockwork.stock(stock, BALANCE + timedelta(days=1))
        await clockwork.pass_(11)
        assert (await s.decide("accept", next(iter(found.values())))).status_code == 200
        assert await held_back()
        assert (await s.ask("POST", "/transfer-releases", json={})).status_code == 201
        assert await held_back()
        assert await clockwork.look() is None
        assert len(clockwork.started) == 2

    linked(scenario)


def test_the_file_of_a_transfer_release_says_where_each_leaves(linked: Run) -> None:
    async def scenario(s: Shop) -> None:
        await save(s, *below("HUB", *STORES))
        await s.stock({**EMPTY, ("I1", "HUB"): "1000,,,,0"})
        await s.calculated()
        rows = await transfers(s)
        assert (await s.decide("accept", *rows.values())).status_code == 200
        made = (await s.ask("POST", "/transfer-releases", json={})).json()
        assert (made["lines"], made["left"]) == (len(rows), 0)
        async with working(s):
            asked = await s.ask("POST", f"/transfer-releases/{made['id']}/exports", VIEWER, json={"format": "csv"})
            assert asked.status_code == 202, asked.text
            export = asked.json()["id"]

            async def read() -> dict[str, Any]:
                found: dict[str, Any] = (await s.ask("GET", f"/exports/{export}")).json()
                return found

            ended = await until(read, lambda body: body["status"] != "queued")
        assert (ended["status"], ended["kind"], ended["rows"]) == ("ready", "release", len(rows)), ended
        told = pacsv.read_csv(io.BytesIO(await downloaded(s.grid.api, s.grid.acme, export))).to_pylist()
        assert {(line["location_code"], line["source_location_code"], line["quantity"]) for line in told} == {
            (place, "HUB", row["quantity"]) for place, row in rows.items()
        }
        purchase = await s.ask("POST", f"/purchase-releases/{made['id']}/exports", json={"format": "csv"})
        assert purchase.status_code == 404

    linked(scenario)


def test_the_database_keeps_kinds_apart(linked: Run) -> None:
    """A transfer has a source, is never raised, and is in no release of purchases, whatever the code does."""

    async def scenario(s: Shop) -> None:
        await save(s, *below("HUB", *STORES))
        await s.stock({**EMPTY, ("I1", "HUB"): "1000,,,,0"})
        await s.calculated()
        row = next(iter((await transfers(s)).values()))
        release = uuid.uuid4()
        await s.grid.admin.execute(
            "INSERT INTO inventory.purchase_releases (tenant_id, id, created_by, lines) VALUES ($1, $2, 'x', 1)",
            *(s.grid.acme.tenant_id, release),
        )
        exported = (
            "state = 'exported', decided_at = now(), decided_by = 'x', released_on = now(), counts_until = now(), "
            f"release_id = '{release}'"
        )
        update = "UPDATE inventory.recommendations SET revision = revision + 1, {} WHERE id = $1"
        await s.grid.admin.execute(
            update.format("state = 'accepted', decided_at = now(), decided_by = 'x'"), uuid.UUID(row["id"])
        )
        for change in ("source_location_code = NULL", "quantity = quantity + 1", "kind = 'purchase'", exported):
            with pytest.raises(asyncpg.IntegrityConstraintViolationError):
                await s.grid.admin.execute(update.format(change), uuid.UUID(row["id"]))

    linked(scenario)


def test_a_downgrade_stops_while_there_is_a_transfer(migrated: str) -> None:
    """The version before would read it as a purchase. One that is only a purchase does not stop it."""

    async def suggested(kind: str, source: str | None, asked: float | None) -> None:
        admin = await connect_as(ADMIN, migrated)
        try:
            await admin.execute("SET session_replication_role = replica")  # no calculation, for a row that is alone
            await admin.execute(
                "INSERT INTO inventory.recommendations (tenant_id, id, calculation_id, kind, urgency, item_code, "
                "location_code, source_location_code, order_date, lead_time_days, review_days, expected_receipt, "
                "quantity, suggested_quantity, requested_quantity, need, position, reorder_point, order_up_to, "
                "below_reorder_point) VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), $1, 0, 'A', "
                "'L1', $2, now(), 1, 7, now(), 5, 5, $3, 5, 0, 5, 5, true)",
                *(kind, source, asked),
            )
        finally:
            await admin.close()

    before = "5f1c8e3a9d27-1"
    asyncio.run(suggested("purchase", None, None))
    command.downgrade(alembic_config(), before)
    command.upgrade(alembic_config(), "head")
    asyncio.run(suggested("transfer", "L2", 5.0))
    with pytest.raises(DBAPIError, match="recommendations_downgrade_check"):
        command.downgrade(alembic_config(), before)


def test_a_downgrade_stops_while_a_limit_has_a_unit(migrated: str) -> None:
    """The version before would read its number as the items' own units."""

    async def saved(unit: str | None) -> None:
        admin = await connect_as(ADMIN, migrated)
        try:
            await admin.execute(
                "WITH made AS (INSERT INTO inventory.supply_networks (tenant_id, version, created_by, locations) "
                "VALUES (gen_random_uuid(), 1, 'x', 1) RETURNING tenant_id) "
                "INSERT INTO inventory.supply_network_locations (tenant_id, version, location_code, "
                "shipping_quantity, shipping_days, shipping_unit, sells_directly) "
                "SELECT tenant_id, 1, 'HUB', 5, 7, $1, true FROM made",
                unit,
            )
        finally:
            await admin.close()

    before = "b83d5f0a2c71-1"
    asyncio.run(saved(None))
    command.downgrade(alembic_config(), before)
    command.upgrade(alembic_config(), "head")
    asyncio.run(saved("KG"))
    with pytest.raises(DBAPIError, match="supply_network_locations_downgrade_check"):
        command.downgrade(alembic_config(), before)
