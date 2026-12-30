"""Purchase calculations that start by themselves (issue #553), on the shop of `test_recommendations.py`. The marks are
aged, not waited for. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from test_ingestion import grants, runtime
from test_recommendations import (  # noqa: F401 - `built` and `shop` are fixtures
    BALANCE,
    TODAY,
    Run,
    Shop,
    built,
    published,
    shop,
    working,
)
from test_upload_routes import until

from horizon.core.db_roles import API
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.outbox import write_event
from horizon.core.permissions import APPROVER, DEMAND_PLANNER, SUPPLY_PLANNER, VIEWER
from horizon.core.schedules import run_due
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.outbox_dispatch import deliver_event
from horizon.entrypoints.scheduler import starters
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory.application import automatic
from horizon.modules.inventory.domain.automatic import LOOK, START_KIND, URGENT_TOPIC
from horizon.modules.planning import api as planning

pytestmark = [pytest.mark.integration, pytest.mark.slow]

SETTINGS = "/inventory/replenishment-settings"
NONE_LEFT = {("I1", "L0"): "0,,,,0"}
DECIDED = "SELECT decided_at FROM inventory.replenishment_automation WHERE tenant_id = $1"


class Clockwork:
    """The outbox's worker and the scheduler, by hand."""

    def __init__(self, s: Shop) -> None:
        self.shop, self.admin, self.acme = s, s.grid.admin, s.grid.acme
        self.started: list[uuid.UUID] = []  # the workflows that were started
        self.loading = False
        self.refused = 0  # of the next starts, how many Temporal refuses

    async def publish(self, tenant: TenantContext | None = None) -> None:
        """The event of a publication, and its delivery."""
        await self.happen(planning.PUBLISHED_TOPIC, {"plan_version_id": self.shop.plan.id}, tenant)

    async def happen(self, topic: str, payload: dict[str, str | int], tenant: TenantContext | None = None) -> None:
        event_id, work, context = uuid.uuid4(), self.shop.grid.work, tenant or self.acme
        async with work.transaction(context) as connection:
            await write_event(connection, context, event_id, topic, payload)
        await self.deliver(topic, context)

    async def deliver(self, topic: str, tenant: TenantContext | None = None, *, again: bool = False) -> int:
        """Hand on the events of the topic that wait, or all of them again."""
        work, context = self.shop.grid.work, tenant or self.acme
        if again:
            await self.admin.execute("UPDATE core.outbox SET dispatched_at = NULL WHERE topic = $1", topic)
        found = await self.admin.fetch(
            "SELECT event_id FROM core.outbox WHERE tenant_id = $1 AND topic = $2 AND dispatched_at IS NULL",
            *(context.tenant_id, topic),
        )
        for row in found:
            assert await deliver_event(work, context, row["event_id"], automatic.consumers(work))
        return len(found)

    async def stock(self, balances: dict[tuple[str, str], str] = NONE_LEFT, day: date = BALANCE) -> None:
        """New balances, loaded and told as the worker does."""
        snapshot = await self.shop.stock(balances, day)
        await ingestion.tell_balances(self.shop.grid.work, self.acme, snapshot)
        await self.deliver(ingestion.BALANCES_LOADED_TOPIC)

    async def pass_(self, minutes: int) -> None:
        """Time passes: what happened gets older."""
        await self.admin.execute(
            "UPDATE inventory.replenishment_automation SET first_event_at = first_event_at - $1::interval, "
            "last_event_at = last_event_at - $1::interval, due_at = due_at - $1::interval, "
            "decided_at = decided_at - $1::interval",
            timedelta(minutes=minutes),
        )

    async def now(self) -> datetime:
        found: datetime = await self.admin.fetchval("SELECT now()")
        return found

    async def look(self, tenant: TenantContext | None = None, now: datetime | None = None) -> datetime | None:
        """The scheduler looks at the tenant once. The plan is not ready while `loading`."""

        async def start(_: TenantContext, calculation_id: uuid.UUID) -> None:
            if self.refused:
                self.refused -= 1
                raise WorkflowsUnavailable("not now")
            self.started.append(calculation_id)

        async def find_plan(context: TenantContext, version_id: uuid.UUID) -> tuple[uuid.UUID, int]:
            if self.loading:
                raise planning.GridNotReady("not yet", retry_after=1)
            return await planning.published_plan(database, None)(context, version_id)

        async with runtime(API) as (database, _):
            return await automatic.advance(
                database, tenant or self.acme, now or await self.now(), find_plan=find_plan, start=start
            )

    async def calculations(self) -> list[dict[str, Any]]:
        """The newest first."""
        found: list[dict[str, Any]] = (await self.shop.ask("GET", "/replenishment-calculations")).json()["items"]
        return found

    async def finish(self, today: date = TODAY) -> dict[str, Any]:
        """The worker ends the calculation that runs."""
        newest = (await self.calculations())[0]
        assert newest["status"] == "running"
        await self.shop.work(newest["id"], today)
        ended = (await self.calculations())[0]
        assert ended["status"] == "completed", ended
        return ended

    async def wanted(self) -> bool:
        first = await self.admin.fetchval(
            "SELECT first_event_at FROM inventory.replenishment_automation WHERE tenant_id = $1", self.acme.tenant_id
        )
        return first is not None


@pytest.fixture
def clockwork(shop: Run) -> Callable[[Callable[[Clockwork], Awaitable[None]]], None]:  # noqa: F811
    """The shop with nothing wanted, nothing told and nothing decided."""

    async def forget(s: Shop) -> None:
        await s.grid.admin.execute(
            "DELETE FROM core.outbox; DELETE FROM core.consumed_events; "
            "DELETE FROM inventory.replenishment_automation; "
            "DELETE FROM core.due_work WHERE kind = 'replenishment-start'"
        )

    def run(scenario: Callable[[Clockwork], Awaitable[None]]) -> None:
        shop(lambda s: scenario(Clockwork(s)))

    shop(forget)
    return run


Scenario = Callable[[Callable[[Clockwork], Awaitable[None]]], None]


# ---- what starts one --------------------------------------------------------------------------------------- #


def test_a_publication_starts_one_calculation(clockwork: Scenario) -> None:
    """With what the scheduler registers, and a worker."""

    async def scenario(c: Clockwork) -> None:
        s = c.shop
        await c.stock()
        await c.pass_(11)
        await c.look()
        await c.finish()
        s.plan = await published(s.grid)
        assert await c.deliver(planning.PUBLISHED_TOPIC) == 1
        async with runtime(API) as (database, _), working(s):
            only = {START_KIND: starters(database, s.grid.temporal, grants())[START_KIND]}
            assert (await run_due(database.engine, only)).started == 0  # its 10 minutes are not over
            await c.pass_(11)
            tick = await run_due(database.engine, only)
            assert (tick.started, tick.failed) == (1, 0)

            async def newest() -> dict[str, Any]:
                return (await c.calculations())[0]

            ended = await until(newest, lambda one: one["status"] != "running")
            assert ended["plan_version_id"] == s.plan.id  # it ran; the balances of this file may be old by now
            assert (await run_due(database.engine, only)).started == 0
        made, _ = await c.calculations()
        (requested, *_) = await s.events(made["id"])
        assert requested[0] == "replenishment_calculation.requested"
        actor = await c.admin.fetchval(
            "SELECT created_by FROM inventory.replenishment_calculations WHERE id = $1", uuid.UUID(made["id"])
        )
        assert START_KIND in actor

    clockwork(scenario)


def test_newer_balances_start_one_on_the_published_plan(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.stock()
        await c.pass_(11)
        assert await c.look() is None
        assert len(c.started) == 1
        first = await c.finish()
        assert first["plan_version_id"] == c.shop.plan.id
        await c.stock(day=BALANCE + timedelta(days=1))
        await c.pass_(11)
        assert await c.look() is None
        assert len(c.started) == 2
        assert (await c.finish())["balance_day"] == str(BALANCE + timedelta(days=1))

    clockwork(scenario)


def test_older_balances_and_a_repeated_event_start_none(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.stock()
        await c.publish()
        await c.pass_(11)
        await c.look()
        await c.finish()
        for topic in (ingestion.BALANCES_LOADED_TOPIC, planning.PUBLISHED_TOPIC):
            assert await c.deliver(topic, again=True) == 1
        assert not await c.wanted()  # each has one effect
        older: dict[str, str | int] = {"snapshot_id": str(uuid.uuid4()), "last_day": str(BALANCE - timedelta(days=1))}
        await c.happen(ingestion.BALANCES_LOADED_TOPIC, older)
        assert not await c.wanted()
        # The outbox forgets an event in time, and a forecast run tells the newest balances again.
        await c.admin.execute("DELETE FROM core.consumed_events")
        await c.deliver(ingestion.BALANCES_LOADED_TOPIC, again=True)
        assert not await c.wanted()
        # A publication told again after that wants one, which would be the same: none starts.
        await c.publish()
        await c.pass_(11)
        assert await c.look() is None
        assert not await c.wanted() and len(await c.calculations()) == 1

    clockwork(scenario)


def test_a_publication_of_another_scope_starts_none(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.stock()
        await c.pass_(11)
        await c.look()
        await c.finish()
        other = uuid.uuid4()
        await c.admin.execute(
            "INSERT INTO planning.plan_versions (tenant_id, id, scope, version, name, run_id, created_by, status, "
            "submitted_at, submitted_by, published_at, published_by) "
            "SELECT tenant_id, $1, 'other', 1, name, run_id, created_by, 'published', submitted_at, submitted_by, "
            "now(), published_by FROM planning.plan_versions WHERE id = $2",
            *(other, uuid.UUID(c.shop.plan.id)),
        )
        try:
            await c.publish()
            await c.pass_(11)
            assert await c.look() is None
            assert not await c.wanted() and len(await c.calculations()) == 1
        finally:
            await c.admin.execute("DELETE FROM planning.plan_versions WHERE id = $1", other)

    clockwork(scenario)


def test_nothing_starts_without_a_plan_or_balances(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.publish()  # and no balances
        other = c.shop.grid.other
        told: dict[str, str | int] = {"snapshot_id": str(uuid.uuid4()), "last_day": str(BALANCE)}
        await c.happen(ingestion.BALANCES_LOADED_TOPIC, told, other)  # and no plan
        await c.pass_(11)
        assert (await c.look(), await c.look(other)) == (None, None)
        assert c.started == [] and not await c.wanted()
        assert await c.calculations() == []

    clockwork(scenario)


def test_an_event_of_one_tenant_starts_nothing_for_another(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.shop.stock(NONE_LEFT)
        await c.publish(c.shop.grid.other)
        await c.pass_(11)
        assert await c.look() is None
        assert c.started == []
        due = await c.admin.fetch("SELECT tenant_id FROM core.due_work WHERE kind = 'replenishment-start'")
        assert [row["tenant_id"] for row in due] == [c.shop.grid.other.tenant_id]

    clockwork(scenario)


def test_a_plan_that_is_not_loaded_is_tried_again_for_a_day(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.stock()
        await c.pass_(11)
        c.loading = True
        at = await c.look()
        assert at is not None and at - await c.now() <= LOOK
        assert await c.wanted() and c.started == []
        await c.pass_(24 * 60)
        assert await c.look() is None
        assert not await c.wanted()
        c.loading = False
        await c.publish()  # the next event wants one again
        await c.pass_(11)
        assert await c.look() is None
        assert len(c.started) == 1

    clockwork(scenario)


# ---- one at a time ----------------------------------------------------------------------------------------- #


def test_events_close_together_start_one(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.stock()
        await c.pass_(8)
        await c.publish()
        await c.pass_(8)
        at = await c.look()
        assert at is not None and timedelta(0) < at - await c.now() <= timedelta(minutes=2)
        assert c.started == []
        await c.pass_(3)
        assert await c.look() is None
        assert await c.look() is None
        assert len(await c.calculations()) == 1

    clockwork(scenario)


def test_two_schedulers_start_one(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.stock()
        await c.pass_(11)
        now = await c.now()  # the connection it asks on takes one question at a time
        await asyncio.gather(*(c.look(now=now) for _ in range(3)))
        assert len(set(c.started)) == len(await c.calculations()) == 1

    clockwork(scenario)


def test_an_event_during_a_calculation_starts_the_next_after_it(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.stock()
        await c.pass_(11)
        await c.look()
        await c.stock({**NONE_LEFT, ("I2", "L0"): "0,,,,0"}, BALANCE + timedelta(days=1))
        await c.pass_(11)
        at = await c.look()
        assert at is not None and at - await c.now() <= LOOK
        assert len(set(c.started)) == 1
        # What the first one read is not known here, so it is made to have read the balances before.
        await c.finish()
        await c.admin.execute("SET session_replication_role = replica")  # one that has ended never changes
        await c.admin.execute(
            "UPDATE inventory.replenishment_calculations SET balance_day = $1, balance_snapshot_id = $2",
            *(BALANCE, uuid.UUID(int=1)),
        )
        await c.admin.execute("SET session_replication_role = origin")
        assert await c.look() is None
        assert len(set(c.started)) == 2

    clockwork(scenario)


def test_an_event_during_the_start_is_not_lost(clockwork: Scenario, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.stock()
        await c.pass_(70)  # past the hour, so that the new event alone does not hold it back
        read = ingestion.has_inventory

        async def then_published(*args: Any) -> Any:  # noqa: ANN401
            await c.publish()
            return await read(*args)

        with monkeypatch.context() as patched:
            patched.setattr(ingestion, "has_inventory", then_published)
            at = await c.look()
        assert at is not None and c.started == []
        assert await c.wanted()
        assert await c.look() is None
        assert len(c.started) == 1

    clockwork(scenario)


def test_a_start_that_temporal_refused_is_made_again_once(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.stock()
        await c.pass_(11)
        c.refused = 1
        with pytest.raises(WorkflowsUnavailable):
            await c.look()
        (made,) = await c.calculations()
        assert await c.look() is None
        assert c.started == [uuid.UUID(made["id"])]
        assert len(await c.calculations()) == 1

    clockwork(scenario)


# ---- whoever decides --------------------------------------------------------------------------------------- #


def test_each_kind_of_decision_holds_it_back(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        s = c.shop
        await c.stock({(item, "L0"): "0,,,,0" for item in ("I1", "I2")})
        await c.pass_(11)
        await c.look()
        await c.finish()
        first, second = await s.listed()

        async def quantity() -> Any:  # noqa: ANN401
            (row,) = await s.listed(item_code=first["item_code"])
            body = {"revision": row["revision"], "quantity": row["quantity"] * 2}
            return await s.ask("PUT", f"/recommendations/{row['id']}/quantity", json=body)

        async def accept() -> Any:  # noqa: ANN401
            return await s.decide("accept", *await s.listed(item_code=first["item_code"]))

        async def reopen() -> Any:  # noqa: ANN401
            return await s.decide("reopen", *await s.listed("accepted"))

        async def reject() -> Any:  # noqa: ANN401
            return await s.decide("reject", second, reason="budget")

        for decision in (accept, reopen, quantity, accept, reject, s.release):
            await c.admin.execute("UPDATE inventory.replenishment_automation SET decided_at = NULL")
            made = await decision()
            assert made.status_code in (200, 201), made.text
            assert await c.admin.fetchval(DECIDED, c.acme.tenant_id) is not None, decision
        await c.stock(day=BALANCE + timedelta(days=1))
        await c.pass_(11)
        at = await c.look()
        assert at is not None and timedelta(minutes=17) < at - await c.now() < timedelta(minutes=20)
        assert len(c.started) == 1
        await c.pass_(20)
        assert await c.look() is None
        assert len(c.started) == 2

    clockwork(scenario)


def test_a_person_asks_without_waiting(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.stock()
        made = await c.shop.calculated()
        await c.shop.decide("accept", *await c.shop.listed())
        await c.shop.calculated()  # at once, whatever is wanted and whoever has just decided
        assert made["id"] != (await c.calculations())[0]["id"]
        await c.pass_(45)
        assert await c.look() is None  # that one was made from the same plan and balances
        assert c.started == [] and not await c.wanted()

    clockwork(scenario)


# ---- the setting ------------------------------------------------------------------------------------------- #


def test_a_tenant_that_turned_it_off_starts_none(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        s = c.shop
        await c.stock()
        assert (await s.ask("GET", SETTINGS, VIEWER)).json() == {"automatic": True}
        assert (await s.ask("PUT", SETTINGS, json={"automatic": False})).json() == {"automatic": False}
        assert not await c.wanted()  # what was wanted is dropped
        await c.publish()
        await c.stock(day=BALANCE + timedelta(days=1))
        await c.pass_(11)
        assert await c.look() is None
        assert c.started == [] and not await c.wanted()
        assert (await s.calculated())["status"] == "completed"  # a person still can

    clockwork(scenario)


def test_turning_it_on_catches_up(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        await c.shop.ask("PUT", SETTINGS, json={"automatic": False})
        await c.stock()
        assert (await c.shop.ask("PUT", SETTINGS, json={"automatic": True})).status_code == 200
        await c.pass_(11)
        assert await c.look() is None
        assert len(c.started) == 1

    clockwork(scenario)


def test_only_a_supply_planner_changes_it_and_it_is_audited(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        s, tenant = c.shop, str(c.acme.tenant_id)
        before = len(await s.events(tenant))
        for role in (VIEWER, DEMAND_PLANNER, APPROVER):
            assert (await s.ask("PUT", SETTINGS, role, json={"automatic": False})).status_code == 403
        for _ in range(2):  # the second changes nothing
            assert (await s.ask("PUT", SETTINGS, SUPPLY_PLANNER, json={"automatic": False})).status_code == 200
        told = (await s.events(tenant))[before:]
        assert told == [("replenishment_settings.changed", {"automatic": False})]
        other = await s.ask("GET", SETTINGS, VIEWER, tenant=s.grid.other)
        assert other.json() == {"automatic": True}

    clockwork(scenario)


# ---- what a calculation tells ------------------------------------------------------------------------------ #


def test_new_urgent_purchases_are_told_and_known_ones_are_not(clockwork: Scenario) -> None:
    async def scenario(c: Clockwork) -> None:
        async def told() -> list[str]:
            rows = await c.admin.fetch("SELECT payload FROM core.outbox WHERE topic = $1", URGENT_TOPIC)
            payloads = [json.loads(row["payload"]) for row in rows]
            assert all(set(one) == {"calculation_id", "requested_by"} for one in payloads)
            return [one["calculation_id"] for one in payloads]

        s = c.shop
        await c.stock()
        first = await s.calculated()
        assert await told() == [first["id"]]
        await s.calculated()  # the same item
        assert await told() == [first["id"]]
        await s.decide("reject", *await s.listed(), reason="budget")
        await s.calculated()  # proposed again, and known
        assert await told() == [first["id"]]
        await c.stock({**NONE_LEFT, ("I2", "L0"): "0,,,,0"}, BALANCE + timedelta(days=1))
        second = await s.calculated()
        assert sorted(await told()) == sorted([first["id"], second["id"]])
        await c.stock({}, BALANCE + timedelta(days=2))
        await s.calculated()  # nothing is urgent
        assert len(await told()) == 2

    clockwork(scenario)
