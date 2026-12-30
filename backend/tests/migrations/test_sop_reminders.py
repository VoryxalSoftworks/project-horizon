"""Who is told of a deadline of an S&OP cycle or of a demand review, and once (issue #45, 05-planning-engine §7): the
scheduler's tick on fixed times, the outbox, the notices and the mail, on a migrated throwaway database.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

import asyncpg
import pytest
from sqlalchemy import text
from test_ingestion import runtime
from test_notifications import WEB, Outbox
from test_plan_demand_review import SOON as REVIEW_DUE
from test_plan_demand_review import id_of
from test_sop_cycles import START, Cycles, with_cycles

from horizon.core.db_roles import API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.permissions import APPROVER, DEMAND_PLANNER, VIEWER
from horizon.core.schedules import run_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.outbox_dispatch import deliver_event
from horizon.entrypoints.scheduler import starters
from horizon.modules.notifications import api as notifications
from horizon.modules.notifications.application import delivery, notices
from horizon.modules.notifications.domain.notices import Channels, NoticeKind
from horizon.modules.planning import api as planning
from horizon.modules.sop import api as sop

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
DAY = timedelta(days=1)
KINDS = {sop.SOP_DEADLINE_KIND, planning.REVIEW_KIND}
TOPICS = [sop.SOP_DEADLINE_TOPIC, planning.REVIEW_DEADLINE_TOPIC]


@dataclass
class Told:
    cycles: Cycles
    api: UnitOfWork
    work: UnitOfWork
    mailer: Outbox = field(default_factory=Outbox)

    @property
    def acme(self) -> TenantContext:
        return self.cycles.reviews.plans.acme

    async def tick(self, now: datetime) -> None:
        """What is due then is started, and its events are handed on, as the scheduler and the dispatcher do."""
        made = starters(self.api, cast(Any, None), cast(Any, None))  # as the scheduler registers them: no workflow
        ticked = await run_due(self.api.engine, {kind: made[kind] for kind in KINDS}, now=now)
        assert ticked.failed == 0
        await self.deliver()

    async def deliver(self) -> int:
        async with self.work.transaction(self.acme) as connection:
            found = await connection.execute(
                text("SELECT event_id FROM core.outbox WHERE topic = ANY(:topics) AND dispatched_at IS NULL"),
                {"topics": TOPICS},
            )
            waiting = list(found.scalars())
        for event_id in waiting:
            assert await deliver_event(self.work, self.acme, event_id, notifications.consumers(self.work))
        return len(waiting)

    async def of(self, user: str) -> list[tuple[str, str | None, UUID | None]]:
        """The user's notices, the oldest first: the kind, the stage and the task."""
        found, _ = await notices.list_notices(self.api, self.acme, user, PageParams(50, None), unread=False)
        return [(one.kind.value, one.about.sop_stage, one.about.sop_task_id) for one in reversed(found)]


def telling(
    database: str, tenants: list[TenantContext], connect: Connect, scenario: Callable[[Told], Awaitable[None]]
) -> None:
    async def main(cycles: Cycles) -> None:
        async with runtime(API) as (api, _), runtime(WORKER) as (work, _):
            await scenario(Told(cycles, api, work))

    with_cycles(database, tenants, connect, main)


def test_owners_are_told_a_day_before_and_at_the_deadline_once(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(t: Told) -> None:
        c = t.cycles
        bia, gone = await c.reviews.member("bia"), await c.reviews.member("gone")
        cycle = await c.made("default", owners={"demand": [c.ana, bia, gone]})
        await c.reviews.admin.execute("UPDATE tenancy.members SET state = 'disabled' WHERE user_id = $1", gone)

        await t.tick(START - DAY - timedelta(minutes=1))
        assert await t.of(bia) == []
        soon, passed = ("deadline_soon", "demand", None), ("deadline_passed", "demand", None)
        for minutes in (0, 1, 60):
            await t.tick(START - DAY + timedelta(minutes=minutes))
            assert await t.of(bia) == [soon]
        for minutes in (0, 1, 60):
            await t.tick(START + timedelta(minutes=minutes))
            assert await t.of(bia) == [soon, passed]
        assert await t.of(gone) == []
        assert ("deadline_soon", "supply", None) in await t.of(c.ana)  # a day before it too: the next stage's

        [first, *_], _ = await notices.list_notices(t.api, t.acme, bia, PageParams(10, None), unread=False)
        assert first.scope == "default" and str(first.about.sop_cycle_id) == str(id_of(cycle))
        assert first.about.path == "/plans"  # the cycle has no plan yet
        for one in await delivery.due_mail(t.work, t.acme):
            await delivery.send_mail(t.work, t.acme, one, mailer=t.mailer, web_url=WEB)
        mine = [mail for mail in t.mailer.sent if mail.to == f"{bia}@example.test"]
        assert len(mine) == 2 and all(f"{WEB}/plans" in mail.body for mail in mine)

    telling(migrated, tenants, connect, scenario)


def test_an_assignee_is_told_of_an_open_task(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(t: Told) -> None:
        c = t.cycles
        caio = await c.reviews.member("caio", DEMAND_PLANNER)
        cycle = await c.made("default")
        due_at = (START - 2 * DAY).isoformat()
        open_, done, later = [
            await c.task(cycle, assignee=caio, title="Secret of the task", **more)
            for more in ({"due_at": due_at}, {"due_at": due_at}, {})
        ]
        assert (await c.ask("POST", f"{done}:complete", by=caio)).status_code == 200
        await t.tick(START - 3 * DAY)
        await t.tick(START - 2 * DAY)
        told = id_of(open_)
        assert await t.of(caio) == [("deadline_soon", "demand", told), ("deadline_passed", "demand", told)]
        assert await t.of(c.ana) == []  # who owns the stage is told of the stage's
        assert later != open_

        reopened = await c.ask("POST", f"{done}:reopen", by=caio)  # its deadline counts again, and has passed
        assert reopened.status_code == 200, reopened.text
        await t.tick(START - 2 * DAY + timedelta(minutes=1))
        assert (await t.of(caio))[2:] == [("deadline_passed", "demand", id_of(done))]
        for one in await delivery.due_mail(t.work, t.acme):
            await delivery.send_mail(t.work, t.acme, one, mailer=t.mailer, web_url=WEB)
        assert t.mailer.sent and "Secret" not in "".join(mail.subject + mail.body for mail in t.mailer.sent)

    telling(migrated, tenants, connect, scenario)


def test_a_start_repeated_after_a_crash_tells_nobody_twice(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(t: Told) -> None:
        c = t.cycles
        cycle = await c.made("default")
        item = f"stage.{id_of(cycle)}.demand"
        # Two schedulers, and one that stopped before it had written when to look again.
        looks = [sop.remind(t.api, t.acme, item, START - DAY) for _ in range(4)]
        assert set(await asyncio.gather(*looks)) == {START}
        assert await t.deliver() == 1
        async with t.work.transaction(t.acme) as connection:  # and a dispatcher that did not say it was delivered
            await connection.execute(text("UPDATE core.outbox SET dispatched_at = NULL"))
        assert await t.deliver() >= 1
        assert await t.of(c.ana) == [("deadline_soon", "demand", None)]

    telling(migrated, tenants, connect, scenario)


def test_another_deadline_is_reminded_again(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(t: Told) -> None:
        c = t.cycles
        cycle = await c.made("default")
        await t.tick(START - DAY)
        assert len(await t.of(c.ana)) == 1
        body = {"owners": [c.ana], "due_at": (START + timedelta(hours=12)).isoformat()}
        assert (await c.ask("PUT", f"{cycle}/stages/demand", body)).status_code == 200
        await t.tick(START - DAY + timedelta(hours=1))
        assert len(await t.of(c.ana)) == 1  # not of the old one
        await t.tick(START - DAY + timedelta(hours=12))
        assert await t.of(c.ana) == [("deadline_soon", "demand", None), ("deadline_soon", "demand", None)]

    telling(migrated, tenants, connect, scenario)


def test_nobody_is_told_of_a_stage_that_was_passed(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(t: Told) -> None:
        c = t.cycles
        cycle, plan = await c.with_plan()
        item = f"stage.{id_of(cycle)}.demand"
        await sop.remind(t.api, t.acme, item, START - DAY)  # written, and passed before it is delivered
        await c.passes(cycle, "demand")
        assert await t.deliver() == 1
        await t.tick(START - DAY)
        await t.tick(START)
        assert [told for told in await t.of(c.ana) if told[1] == "demand"] == []

        assert (await c.reopen(cycle, "demand")).status_code == 200
        await t.tick(START)
        assert [told[0] for told in await t.of(c.ana) if told[1] == "demand"] == ["deadline_passed"]
        [first, *_], _ = await notices.list_notices(t.api, t.acme, c.ana, PageParams(10, None), unread=False)
        assert first.about.path == f"/plans/{id_of(plan)}"

        before = len(await t.of(c.ana))
        assert (await c.ask("POST", f"{cycle}:cancel")).status_code == 200
        await t.tick(START + 30 * DAY)
        assert len(await t.of(c.ana)) == before
        left = await c.reviews.admin.fetchval("SELECT count(*) FROM core.due_work WHERE kind = $1", "sop-deadline")
        assert left == 0

    telling(migrated, tenants, connect, scenario)


def test_a_demand_review_tells_only_owners_who_have_not_signed(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(t: Told) -> None:
        r = t.cycles.reviews
        ana, bia, plan = await r.member("ana"), await r.member("bia"), await r.plan()
        assert (await r.set(plan, [ana, bia])).status_code == 200
        assert (await r.sign(plan, ana)).status_code == 200
        await t.tick(REVIEW_DUE - DAY)
        assert (await t.of(ana), await t.of(bia)) == ([], [("deadline_soon", None, None)])
        [one], _ = await notices.list_notices(t.api, t.acme, bia, PageParams(10, None), unread=False)
        assert one.about.path == f"/plans/{id_of(plan)}"
        assert (await r.sign(plan, bia)).json()["plan_status"] == "in_review"
        await t.tick(REVIEW_DUE)
        assert (await t.of(ana), len(await t.of(bia))) == ([], 1)

        assert (await r.plans.move(plan, "reopen")).status_code == 200  # a new round: both sign again
        await t.tick(REVIEW_DUE + timedelta(minutes=1))
        assert await t.of(ana) == [("deadline_passed", None, None)]

    telling(migrated, tenants, connect, scenario)


def test_a_user_turns_the_reminders_off(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(t: Told) -> None:
        c = t.cycles
        bia = await c.reviews.member("bia", APPROVER, VIEWER)
        await c.made("default", owners={"demand": [c.ana, bia]})
        off = dict.fromkeys((NoticeKind.DEADLINE_SOON, NoticeKind.DEADLINE_PASSED), Channels(in_app=False, mail=False))
        await notices.set_channels(t.api, t.acme, bia, off)
        await t.tick(START - DAY)
        await t.tick(START)
        assert await t.of(bia) == [] and ("deadline_soon", "demand", None) in await t.of(c.ana)

    telling(migrated, tenants, connect, scenario)
