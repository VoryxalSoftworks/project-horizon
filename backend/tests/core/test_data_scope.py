"""A member's data scope (issue #562): what it may name, its conditions, and the refusal of a query without them."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, cast

import pytest

from horizon.core import data_scope
from horizon.core.clickhouse import ClickHouse, Serving, TenantIdentities
from horizon.core.data_scope import DataScope, Dimension, InvalidDataScope, Limit, Param, ScopeMissing, use_scope
from horizon.core.tenancy import TenantContext

SOUTH = Limit(Dimension.LOCATION, 3, ("South",))
RETAIL = Limit(Dimension.CHANNEL, 1, ("Retail", "Web"))
SCOPE = DataScope(uuid.uuid4(), (SOUTH, RETAIL))
CONTEXT = TenantContext(uuid.uuid4())


@pytest.mark.parametrize(
    "limits",
    [
        (),
        (SOUTH, Limit(Dimension.LOCATION, 1, ("L1",))),
        (Limit(Dimension.LOCATION, 0, ("L1",)),),
        (Limit(Dimension.LOCATION, 9, ("L1",)),),
        (Limit(Dimension.LOCATION, 1, ()),),
        (Limit(Dimension.LOCATION, 1, ("L1", "L1")),),
        (Limit(Dimension.LOCATION, 1, ("",)),),  # the series under no node are nobody's part
        (Limit(Dimension.LOCATION, 1, tuple(f"L{n}" for n in range(201))),),
        (Limit(Dimension.LOCATION, 1, tuple(f"{n:03}" + "é" * 40 for n in range(100))),),
    ],
)
def test_a_scope_that_names_too_little_or_too_much_is_refused(limits: tuple[Limit, ...]) -> None:
    with pytest.raises(InvalidDataScope):
        DataScope(uuid.uuid4(), limits)


def test_the_conditions_name_the_members_under_the_nodes_of_every_hierarchy() -> None:
    version = uuid.uuid4()
    params: dict[str, Param] = {}
    of_nodes, of_members = data_scope.conditions(SCOPE, {Dimension.LOCATION: version}, params, table="f")
    assert of_nodes.startswith("f.location_code IN (SELECT member_code FROM hierarchy_members")
    assert of_members == "f.channel_code IN {scope_channel:Array(String)}"
    assert params == {
        "scope_location": ("South",),
        "scope_location_level": 2,
        "scope_location_version": version,
        "scope_channel": ("Retail", "Web"),
    }
    assert data_scope.conditions(None, {}, params) == []


def test_a_hierarchy_without_a_version_matches_nothing() -> None:
    params: dict[str, Param] = {}
    data_scope.conditions(SCOPE, {}, params)
    assert params["scope_location_version"] == uuid.UUID(int=0)


class Sent:
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def query(self, _: object, sql: str, params: object = None) -> list[dict[str, object]]:
        self.queries.append(sql)
        return []

    async def reader(self, _: object) -> None: ...


def test_a_limited_read_without_the_scope_is_not_sent() -> None:
    asyncio.run(_limited_reads())


async def _limited_reads() -> None:
    store = Sent()
    serving = Serving(cast(ClickHouse, store), cast(TenantIdentities, store))
    params: dict[str, Any] = {}
    limited = " AND ".join(data_scope.conditions(SCOPE, {}, params))
    await serving.query(CONTEXT, "SELECT 1")  # the caller has no scope
    with use_scope(SCOPE):
        await serving.query(CONTEXT, limited, params)
        one_missing = {**params, "scope_channel": ("Retail", "Web", "Other")}
        for sql, sent in (("SELECT 1", {}), (limited.split(" AND ")[0], params), (limited, one_missing)):
            with pytest.raises(ScopeMissing):
                await serving.query(CONTEXT, sql, sent)
    await serving.query(CONTEXT, "SELECT 1")
    assert store.queries == ["SELECT 1", limited, "SELECT 1"]


def test_stock_has_no_part_for_a_customer_or_a_channel() -> None:
    params: dict[str, Param] = {}
    of_location, of_channel = data_scope.conditions(SCOPE, {}, params, stock=True)
    assert "location_code IN" in of_location
    assert of_channel == "empty({scope_channel:Array(String)})"  # a limit has codes: never true
    assert data_scope.conditions(None, {}, params, stock=True) == []


def test_what_is_of_no_plan_is_read_by_the_newest_versions() -> None:
    version = uuid.uuid4()

    async def newest() -> dict[Dimension, uuid.UUID]:
        return {Dimension.LOCATION: version}

    async def scenario() -> None:
        assert await data_scope.newest_versions() == {}  # the caller has no scope
        with use_scope(DataScope(uuid.uuid4(), (RETAIL,))):
            assert await data_scope.newest_versions() == {}  # nor a need of any version
        with use_scope(SCOPE), pytest.raises(ScopeMissing):  # never a guess
            await data_scope.newest_versions()
        with use_scope(SCOPE, newest):
            params: dict[str, Param] = {}
            assert (await data_scope.own_part_now(params)).startswith(" AND location_code IN (SELECT member_code")
            assert params["scope_location_version"] == version

    asyncio.run(scenario())


def test_a_query_without_codes_needs_no_scope() -> None:
    with use_scope(SCOPE):
        with data_scope.no_codes():
            data_scope.check_limited("SELECT max(day) FROM inventory_balance_snapshots", {})
        with pytest.raises(ScopeMissing):
            data_scope.check_limited("SELECT max(day) FROM inventory_balance_snapshots", {})


def test_a_scope_is_kept_as_it_was() -> None:
    assert data_scope.limits_from_json(data_scope.limits_to_json(SCOPE.limits)) == SCOPE.limits
