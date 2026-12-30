"""S&OP cycles over HTTP (issue #45, 05-planning-engine §7), on a migrated throwaway database, with the plans of
`test_plan_versions.py` and the reviews of `test_plan_demand_review.py`. `test_sop_reminders.py` has the deadlines.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from test_ingestion import new_tenant
from test_plan_demand_review import Reviews, id_of, refused, with_reviews
from test_plan_versions import VERSIONS

from horizon.core.db_roles import API
from horizon.core.permissions import (
    APPROVER,
    DEMAND_PLANNER,
    PLANNING_ADMIN,
    ROLES,
    VIEWER,
    Permission,
    permissions_for,
)
from horizon.core.tenancy import TenantContext

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
CYCLES = "/v1/sop-cycles"
STAGES = ("demand", "supply", "pre_sop", "executive", "publish")
START = (datetime.now(UTC) + timedelta(days=5)).replace(microsecond=0)
EVERYBODY = tuple(sorted(ROLES))  # so that a refusal is never for a missing permission


@dataclass
class Cycles:
    """Cycles of the reviews' tenant. `ana` owns every stage of each, unless a test says otherwise."""

    reviews: Reviews
    ana: str

    async def ask(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        by: str | None = None,
        roles: Sequence[str] = EVERYBODY,
        tag: str | None = "*",
        tenant: TenantContext | None = None,
    ) -> httpx.Response:
        plans = self.reviews.plans
        headers = {**plans.api.caller(tenant or plans.acme, tuple(roles)), "x-test-user": by or self.ana}
        if tag is not None:
            headers["If-Match"] = tag
        return await plans.api.http.request(method, path, json=body, headers=headers)

    def body(self, scope: str, month: str = "2030-03", owners: Mapping[str, Sequence[str]] | None = None) -> Any:  # noqa: ANN401
        return {
            "scope": scope,
            "month": month,
            "stages": {
                stage: {
                    "owners": list((owners or {}).get(stage, [self.ana])),
                    "due_at": (START + timedelta(days=place)).isoformat(),
                }
                for place, stage in enumerate(STAGES)
            },
        }

    async def scope_of(self, plan: str) -> str:
        found: str = (await self.reviews.plans.ask("GET", plan)).json()["scope"]
        return found

    async def made(self, scope: str, month: str = "2030-03", owners: Mapping[str, Sequence[str]] | None = None) -> str:
        """The path of a new cycle."""
        made = await self.ask("POST", CYCLES, self.body(scope, month, owners))
        assert made.status_code == 201, made.text
        path: str = made.headers["location"]
        return path

    async def with_plan(self, state: str = "in_review", owners: Mapping[str, Sequence[str]] | None = None) -> Any:  # noqa: ANN401
        """A cycle at its demand stage, and its plan, which gets to `state` before."""
        plan = await self.reviews.plan(state)
        cycle = await self.made(await self.scope_of(plan), owners=owners)
        taken = await self.take(cycle, plan)
        assert taken.status_code == 200, taken.text
        return cycle, plan

    async def take(self, cycle: str, plan: str) -> httpx.Response:
        return await self.ask("PUT", f"{cycle}/plan", {"plan_version_id": str(id_of(plan))})

    async def read(self, cycle: str) -> dict[str, Any]:
        found = await self.ask("GET", cycle, roles=[VIEWER])
        assert found.status_code == 200, found.text
        return found.json()  # type: ignore[no-any-return]

    async def complete(self, cycle: str, stage: str, **options: Any) -> httpx.Response:  # noqa: ANN401
        return await self.ask("POST", f"{cycle}/stages/{stage}:complete", **options)

    async def passes(self, cycle: str, *stages: str) -> None:
        for stage in stages:
            answer = await self.complete(cycle, stage)
            assert answer.status_code == 200, (stage, answer.text)

    async def reopen(self, cycle: str, stage: str, **options: Any) -> httpx.Response:  # noqa: ANN401
        return await self.ask("POST", f"{cycle}/stages/{stage}:reopen", {"reason": "The forecast changed"}, **options)

    async def task(self, cycle: str, stage: str = "demand", **values: Any) -> str:  # noqa: ANN401
        """The path of a new task."""
        body = {"stage": stage, "title": "Check the launches", "assignee": self.ana, **values}
        made = await self.ask("POST", f"{cycle}/tasks", body)
        assert made.status_code == 201, made.text
        return f"{cycle}/tasks/{made.json()['tasks'][-1]['id']}"

    async def audited(self, path: str) -> list[tuple[str, str, dict[str, Any]]]:
        """The events of the cycle or plan, in order: the action, who, and the details but the scope."""
        url = f"/v1/audit-events?target_id={id_of(path)}&limit=1000"
        listed = (await self.ask("GET", url)).json()["items"]
        return [
            (e["action"], e["actor_id"], {k: v for k, v in e["details"].items() if k != "scope"})
            for e in reversed(listed)
        ]

    async def published_events(self) -> int:
        count: int = await self.reviews.admin.fetchval(
            "SELECT count(*) FROM core.outbox WHERE tenant_id = $1 AND topic = 'planning.version_published'",
            self.reviews.plans.acme.tenant_id,
        )
        return count


def with_cycles(
    database: str, tenants: list[TenantContext], connect: Connect, scenario: Callable[[Cycles], Awaitable[None]]
) -> None:
    async def main(reviews: Reviews) -> None:
        await scenario(Cycles(reviews, await reviews.member("ana", APPROVER, DEMAND_PLANNER)))

    with_reviews(database, tenants, connect, main)


def stage_of(cycle: Mapping[str, Any], name: str) -> Any:  # noqa: ANN401
    return cycle["stages"][STAGES.index(name)]


# ---- the stages and their gates ----------------------------------------------------------------------------- #


def test_five_stages_end_with_the_published_plan(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, plan = await c.with_plan()
        before = await c.read(cycle)
        assert (before["status"], before["stage"], before["month"]) == ("running", "demand", "2030-03")
        assert [stage["stage"] for stage in before["stages"]] == list(STAGES)
        assert stage_of(before, "demand")["owners"] == [{"user_id": c.ana, "email": f"{c.ana}@example.test"}]
        assert not any(stage["overdue"] or stage["passed_at"] for stage in before["stages"])

        for place, stage in enumerate(STAGES):
            for other in STAGES[place + 1 :]:
                refused(await c.complete(cycle, other), 409, "sop_stage_not_current")
            assert await c.reviews.plans.status(plan) == "in_review"
            answer = await c.complete(cycle, stage)
            assert answer.status_code == 200, answer.text
            assert answer.headers["etag"] != "" and answer.json() == await c.read(cycle)

        done = await c.read(cycle)
        assert (done["status"], done["stage"]) == ("published", "publish") and done["ended_at"]
        assert all(stage["passed_by"]["user_id"] == c.ana for stage in done["stages"])
        assert await c.reviews.plans.status(plan) == "published"
        assert (await c.reviews.plans.ask("GET", plan)).json()["published_by"] == c.ana
        assert await c.published_events() == 1
        for answer in (
            await c.complete(cycle, "publish"),
            await c.reopen(cycle, "publish"),
            await c.ask("POST", f"{cycle}:cancel"),
            await c.take(cycle, plan),
        ):
            refused(answer, 409, "sop_cycle_over")

    with_cycles(migrated, tenants, connect, scenario)


def test_demand_passes_only_with_a_plan_in_review(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(c: Cycles) -> None:
        plan = await c.reviews.plan("draft")
        cycle = await c.made(await c.scope_of(plan))
        refused(await c.complete(cycle, "demand"), 409, "sop_plan_not_ready")  # it has none
        assert (await c.take(cycle, plan)).status_code == 200
        refused(await c.complete(cycle, "demand"), 409, "sop_plan_not_ready")  # a draft
        assert (await c.read(cycle))["stage"] == "demand" and (await c.read(cycle))["moves"] == []

        # The demand review sends it to review, as it does outside a cycle.
        bia = await c.reviews.member("bia")
        assert (await c.reviews.set(plan, [bia])).status_code == 200
        assert (await c.reviews.sign(plan, bia)).json()["plan_status"] == "in_review"
        await c.passes(cycle, "demand")
        assert (await c.read(cycle))["stage"] == "supply"

    with_cycles(migrated, tenants, connect, scenario)


def test_a_cycle_takes_a_plan_of_its_scope_that_no_other_has(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, plan = await c.with_plan()
        scope = await c.scope_of(plan)
        next_month = await c.made(scope, "2030-04")
        refused(await c.take(next_month, plan), 409, "sop_plan_refused")
        refused(await c.take(next_month, await c.reviews.plan()), 409, "sop_plan_refused")  # of another scope
        refused(await c.take(next_month, f"{VERSIONS}/{uuid.uuid4()}"), 404, "plan_version_not_found")
        for state in ("published", "superseded", "frozen"):
            ended = await c.reviews.plan(state)
            refused(await c.take(await c.made(await c.scope_of(ended)), ended), 409, "sop_plan_refused")

        await c.passes(cycle, "demand")
        refused(await c.take(cycle, plan), 409, "sop_stage_not_current")
        refused(await c.ask("POST", CYCLES, c.body(scope, "2030-04")), 409, "sop_cycle_exists")
        assert (await c.ask("POST", f"{cycle}:cancel")).status_code == 200
        assert (await c.take(next_month, plan)).status_code == 200  # the cancelled one has it no more
        assert (await c.ask("POST", CYCLES, c.body(scope))).status_code == 201  # and its month is free

    with_cycles(migrated, tenants, connect, scenario)


def test_an_open_task_holds_the_gate(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, _ = await c.with_plan()
        done, dropped = await c.task(cycle), await c.task(cycle)
        await c.task(cycle, "supply")  # of a later stage: it holds only that one
        refused(await c.complete(cycle, "demand"), 409, "sop_tasks_open")
        assert (await c.ask("POST", f"{done}:complete")).status_code == 200
        refused(await c.complete(cycle, "demand"), 409, "sop_tasks_open")
        assert (await c.ask("POST", f"{dropped}:cancel")).status_code == 200
        await c.passes(cycle, "demand")
        refused(await c.complete(cycle, "supply"), 409, "sop_tasks_open")
        # A stage that was passed keeps its tasks as they were.
        refused(await c.ask("POST", f"{done}:reopen"), 409, "sop_stage_passed")
        refused(
            await c.ask("POST", f"{cycle}/tasks", {"stage": "demand", "title": "Late", "assignee": c.ana}),
            409,
            "sop_stage_passed",
        )

    with_cycles(migrated, tenants, connect, scenario)


def test_a_changed_plan_holds_the_later_gates(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, plan = await c.with_plan()
        await c.passes(cycle, "demand")
        # No route does this while the cycle has the plan. The gate does not count on it.
        for status in ("draft", "in_review"):
            await c.reviews.admin.execute(
                "UPDATE planning.plan_versions SET revision = revision + 1, status = $2 WHERE id = $1",
                id_of(plan),
                status,
            )
            refused(await c.complete(cycle, "supply"), 409, "sop_plan_changed")
        assert (await c.read(cycle))["stage"] == "supply"

    with_cycles(migrated, tenants, connect, scenario)


def test_only_an_owner_who_may_approve_passes_a_stage(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, plan = await c.with_plan()
        bia = await c.reviews.member("bia")
        refused(await c.complete(cycle, "demand", by=bia), 403, "forbidden")  # no owner, whatever the roles
        refused(await c.complete(cycle, "demand", roles=[PLANNING_ADMIN]), 403, "forbidden")  # who may not approve
        assert (await c.complete(cycle, "demand", roles=[APPROVER])).status_code == 200
        await c.passes(cycle, "supply", "pre_sop", "executive")
        refused(await c.complete(cycle, "publish", by=bia), 403, "forbidden")
        assert await c.reviews.plans.status(plan) == "in_review"

        # An owner of a stage is an active member who may pass it.
        scope = f"s-{uuid.uuid4().hex[:8]}"
        planner = await c.reviews.member("planner", DEMAND_PLANNER)
        invited = await c.reviews.member("invited", state="invited")
        for wrong in (planner, invited, "nobody"):
            answer = await c.ask("POST", CYCLES, c.body(scope, owners={"executive": [c.ana, wrong]}))
            refused(answer, 422, "unknown_sop_member")
        assert (await c.ask("GET", f"{CYCLES}?scope={scope}")).json()["items"] == []

    with_cycles(migrated, tenants, connect, scenario)


def test_reopening_demand_sends_the_plan_back_to_draft(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, plan = await c.with_plan("draft")
        bia = await c.reviews.member("bia")
        await c.reviews.set(plan, [bia])
        await c.reviews.sign(plan, bia)
        refused(await c.reopen(cycle, "supply"), 409, "sop_stage_not_passed")
        await c.passes(cycle, "demand", "supply", "pre_sop")

        back = await c.reopen(cycle, "supply")  # the plan stays in review
        assert back.status_code == 200, back.text
        found = back.json()
        assert (found["stage"], await c.reviews.plans.status(plan)) == ("supply", "in_review")
        assert [stage["round"] for stage in found["stages"]] == [1, 2, 2, 1, 1]
        assert [bool(stage["passed_at"]) for stage in found["stages"]] == [True, False, False, False, False]
        await c.passes(cycle, "supply")

        again = await c.reopen(cycle, "demand")
        assert again.status_code == 200, again.text
        assert (again.json()["stage"], await c.reviews.plans.status(plan)) == ("demand", "draft")
        review = await c.reviews.read(plan)  # signed again, in a round of its own
        assert review["round"] == 2 and await c.reviews.signed(plan) == set()
        assert (await c.reviews.sign(plan, bia)).json()["plan_status"] == "in_review"
        # In review, but the stage was not passed yet: it goes back all the same.
        assert (await c.reopen(cycle, "demand")).status_code == 200
        assert await c.reviews.plans.status(plan) == "draft"
        refused(await c.reopen(cycle, "demand"), 409, "sop_stage_not_passed")
        await c.reviews.sign(plan, bia)
        await c.passes(cycle, *STAGES)
        assert await c.reviews.plans.status(plan) == "published"

    with_cycles(migrated, tenants, connect, scenario)


# ---- the publication belongs to the cycle ------------------------------------------------------------------- #


def test_a_plan_in_a_cycle_is_not_published_or_reopened_directly(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, plan = await c.with_plan()
        moves = c.reviews.plans.move
        for stages in ((), ("demand",), ("supply", "pre_sop", "executive")):
            await c.passes(cycle, *stages)
            for move in ("publish", "reopen"):
                refused(await moves(plan, move), 409, "plan_in_sop_cycle")
                refused(await moves(plan, move, *EVERYBODY), 409, "plan_in_sop_cycle")
        assert await c.reviews.plans.status(plan) == "in_review" and await c.published_events() == 0
        assert "plan_version.published" not in [action for action, _, _ in await c.audited(plan)]

        # Once the cycle is cancelled the plan is its own again.
        assert (await c.ask("POST", f"{cycle}:cancel")).status_code == 200
        assert (await moves(plan, "reopen")).status_code == 200
        assert (await moves(plan, "submit")).status_code == 200
        assert (await moves(plan, "publish")).status_code == 200

    with_cycles(migrated, tenants, connect, scenario)


def test_a_plan_outside_a_cycle_moves_as_before(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(c: Cycles) -> None:
        _, taken = await c.with_plan()
        plans = c.reviews.plans
        run_id = (await plans.ask("GET", taken)).json()["run_id"]
        plan = await plans.made(run_id, "in_review")  # of the same scope as the cycle's
        assert (await plans.move(plan, "reopen")).json()["status"] == "draft"
        assert (await plans.move(plan, "submit")).json()["status"] == "in_review"
        published = await plans.move(plan, "publish")
        assert (published.status_code, published.json()["status"]) == (200, "published")
        actions = [action for action, _, _ in await c.audited(plan)]
        assert actions == [
            f"plan_version.{done}" for done in ("created", "submitted", "reopened", "submitted", "published")
        ]
        assert await c.published_events() == 1 and await plans.status(taken) == "in_review"

    with_cycles(migrated, tenants, connect, scenario)


def test_two_owners_pass_a_stage_at_once(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(c: Cycles) -> None:
        bia = await c.reviews.member("bia")
        cycle, plan = await c.with_plan(owners=dict.fromkeys(STAGES, [c.ana, bia]))
        for stage in STAGES:
            tag = (await c.ask("GET", cycle)).headers["etag"]
            answers = await asyncio.gather(*(c.complete(cycle, stage, by=by, tag=tag) for by in (c.ana, bia)))
            assert sorted(answer.status_code for answer in answers) == [200, 412], stage
        assert await c.reviews.plans.status(plan) == "published" and await c.published_events() == 1
        passed = [move["stage"] for move in (await c.read(cycle))["moves"]]
        assert passed == list(reversed(STAGES))  # each once
        actions = [action for action, _, _ in await c.audited(plan)]
        assert actions.count("plan_version.published") == 1

        # And without a version of the cycle to compare: the stage is no longer current.
        cycle, plan = await c.with_plan(owners=dict.fromkeys(STAGES, [c.ana, bia]))
        await c.passes(cycle, *STAGES[:-1])
        answers = await asyncio.gather(*(c.complete(cycle, "publish", by=by) for by in (c.ana, bia)))
        assert sorted(answer.status_code for answer in answers) == [200, 409]
        assert await c.published_events() == 2

    with_cycles(migrated, tenants, connect, scenario)


def test_a_direct_publication_races_a_cycle_that_takes_the_plan(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(c: Cycles) -> None:
        for _ in range(6):
            plan = await c.reviews.plan("in_review")
            cycle = await c.made(await c.scope_of(plan))
            tag = (await c.reviews.plans.ask("GET", plan)).headers["etag"]
            published, taken = await asyncio.gather(c.reviews.plans.move(plan, "publish", tag=tag), c.take(cycle, plan))
            if published.status_code == 200:
                refused(taken, 409, "sop_plan_refused")
            else:
                refused(published, 409, "plan_in_sop_cycle")
                assert taken.status_code == 200, taken.text

    with_cycles(migrated, tenants, connect, scenario)


# ---- the plan of the cycle: owners, deadlines and tasks ------------------------------------------------------ #


def test_the_admin_sets_owners_and_deadlines(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, _ = await c.with_plan()
        bia = await c.reviews.member("bia")

        async def set_stage(stage: str, days: float, *owners: str) -> httpx.Response:
            due_at = (START + timedelta(days=days)).isoformat()
            return await c.ask("PUT", f"{cycle}/stages/{stage}", {"owners": list(owners), "due_at": due_at})

        tag = (await c.ask("GET", cycle)).headers["etag"]
        same = await set_stage("supply", 1, c.ana)
        assert same.headers["etag"] == tag  # the same again changes nothing
        changed = await set_stage("supply", 1.5, bia, c.ana)
        assert changed.status_code == 200 and changed.headers["etag"] != tag
        assert [one["user_id"] for one in stage_of(changed.json(), "supply")["owners"]] == sorted([c.ana, bia])
        for days in (-1, 3):  # before demand's, and after pre-S&OP's
            refused(await set_stage("supply", days, c.ana), 422, "invalid_sop_cycle")
        refused(await set_stage("supply", -30, c.ana), 422, "invalid_sop_cycle")
        refused(await set_stage("supply", 1, "nobody"), 422, "unknown_sop_member")
        await c.passes(cycle, "demand")
        refused(await set_stage("demand", 0.5, c.ana), 409, "sop_stage_passed")

        stale = await c.ask("POST", f"{cycle}:cancel", tag=tag)
        refused(stale, 412, "precondition_failed")
        refused(await c.ask("POST", f"{cycle}:cancel", tag=None), 428, "precondition_required")
        for month in ("2030-13", "2030-3", "march"):
            refused(await c.ask("POST", CYCLES, c.body("other", month)), 422, "validation_failed")
        backwards = c.body("other")
        backwards["stages"]["publish"]["due_at"] = START.isoformat()
        refused(await c.ask("POST", CYCLES, backwards), 422, "invalid_sop_cycle")

    with_cycles(migrated, tenants, connect, scenario)


def test_a_task_is_assigned_to_a_member_who_marks_it_done(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, _ = await c.with_plan()
        caio = await c.reviews.member("caio", DEMAND_PLANNER)
        viewer = await c.reviews.member("viewer", VIEWER)
        planner, admin = [DEMAND_PLANNER], [PLANNING_ADMIN]
        body = {"stage": "demand", "title": "  Check the launches ", "assignee": caio, "due_at": START.isoformat()}
        refused(await c.ask("POST", f"{cycle}/tasks", body, by=caio, roles=planner), 403, "forbidden")
        refused(await c.ask("POST", f"{cycle}/tasks", {**body, "assignee": viewer}), 422, "unknown_sop_member")
        refused(
            await c.ask("POST", f"{cycle}/tasks", {**body, "due_at": "2020-01-01T00:00:00Z"}), 422, "invalid_sop_cycle"
        )
        refused(await c.ask("POST", f"{cycle}/tasks", {**body, "title": "  "}), 422, "validation_failed")

        made = await c.ask("POST", f"{cycle}/tasks", body, by="the-admin", roles=admin)
        assert made.status_code == 201, made.text
        [task] = made.json()["tasks"]
        assert (task["title"], task["assignee"]["user_id"], task["status"]) == ("Check the launches", caio, "open")
        path = f"{cycle}/tasks/{task['id']}"

        refused(await c.ask("POST", f"{path}:complete", by=viewer, roles=planner), 403, "forbidden")
        refused(await c.ask("POST", f"{path}:cancel", by=caio, roles=planner), 403, "forbidden")
        refused(await c.ask("PATCH", path, {"title": "Mine"}, by=caio, roles=planner), 403, "forbidden")
        done = await c.ask("POST", f"{path}:complete", by=caio, roles=planner)
        assert done.status_code == 200, done.text
        [task] = done.json()["tasks"]
        assert (task["status"], task["ended_by"]["user_id"]) == ("done", caio) and task["ended_at"]
        refused(await c.ask("POST", f"{path}:complete", by=caio, roles=planner), 409, "sop_task_wrong_state")
        refused(await c.ask("PATCH", path, {"title": "Another"}), 409, "sop_task_wrong_state")
        again = await c.ask("POST", f"{path}:reopen", by=caio, roles=planner)
        assert again.json()["tasks"][0]["status"] == "open" and again.json()["tasks"][0]["ended_by"] is None

        changed = await c.ask("PATCH", path, {"assignee": c.ana, "due_at": None})
        [task] = changed.json()["tasks"]
        assert (task["title"], task["assignee"]["user_id"], task["due_at"]) == ("Check the launches", c.ana, None)
        kept = await c.ask("PATCH", path, {"title": None})  # left out: as it is
        assert kept.headers["etag"] == changed.headers["etag"]
        assert (await c.ask("POST", f"{path}:cancel")).status_code == 200
        refused(await c.ask("POST", f"{path}:reopen"), 409, "sop_task_wrong_state")
        refused(await c.ask("POST", f"{cycle}/tasks/{uuid.uuid4()}:complete"), 404, "sop_task_not_found")

    with_cycles(migrated, tenants, connect, scenario)


def test_a_repeated_creation_makes_one(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(c: Cycles) -> None:
        scope = f"s-{uuid.uuid4().hex[:8]}"
        plans = c.reviews.plans
        headers = {**plans.api.caller(plans.acme, EVERYBODY), "x-test-user": c.ana, "Idempotency-Key": "k-1"}
        first, second = [await plans.api.http.post(CYCLES, json=c.body(scope), headers=headers) for _ in range(2)]
        assert (first.status_code, first.json()) == (201, second.json())
        body = {"stage": "demand", "title": "Once", "assignee": c.ana}
        path = f"{first.headers['location']}/tasks"
        for _ in range(2):
            made = await plans.api.http.post(path, json=body, headers={**headers, "Idempotency-Key": "k-2"})
            assert made.status_code == 201, made.text
        assert len((await c.read(first.headers["location"]))["tasks"]) == 1

    with_cycles(migrated, tenants, connect, scenario)


# ---- who may do what, and what stays ------------------------------------------------------------------------- #


def test_each_route_needs_its_permission(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(c: Cycles) -> None:
        nowhere = f"{CYCLES}/{uuid.uuid4()}"
        task = f"{nowhere}/tasks/{uuid.uuid4()}"
        stage = {"owners": [c.ana], "due_at": START.isoformat()}
        routes: list[tuple[Permission, str, str, Any]] = [
            (Permission.DATA_READ, "GET", nowhere, None),
            (Permission.DATA_READ, "GET", CYCLES, None),
            (Permission.SOP_TEMPLATES_CONFIGURE, "PUT", f"{nowhere}/stages/demand", stage),
            (Permission.SOP_TEMPLATES_CONFIGURE, "POST", f"{nowhere}:cancel", None),
            (Permission.CONSENSUS_EDIT, "PUT", f"{nowhere}/plan", {"plan_version_id": str(uuid.uuid4())}),
            (Permission.STAGES_APPROVE, "POST", f"{nowhere}/stages/demand:complete", None),
            (Permission.PLANS_PUBLISH, "POST", f"{nowhere}/stages/demand:reopen", {"reason": "why"}),
            (Permission.COMMENTS_WRITE, "POST", f"{nowhere}/tasks", {"stage": "demand", "title": "T", "assignee": "u"}),
            (Permission.COMMENTS_WRITE, "PATCH", task, {"title": "T"}),
            *((Permission.COMMENTS_WRITE, "POST", f"{task}:{move}", None) for move in ("complete", "reopen", "cancel")),
        ]
        for role in sorted(ROLES):
            holds = permissions_for([role])
            for permission, method, path, body in routes:
                answer = await c.ask(method, path, body, roles=[role])
                allowed = 200 if path == CYCLES else 404
                assert answer.status_code == (allowed if permission in holds else 403), (role, method, path)
            made = await c.ask("POST", CYCLES, c.body(f"by-{role}"), roles=[role])
            assert made.status_code == (201 if Permission.SOP_TEMPLATES_CONFIGURE in holds else 403), role

    with_cycles(migrated, tenants, connect, scenario)


def test_passes_and_reopenings_are_recorded_and_never_change(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, plan = await c.with_plan()
        await c.passes(cycle, "demand", "supply")
        await c.reopen(cycle, "supply")
        moves = (await c.read(cycle))["moves"]
        assert [(one["stage"], one["kind"], one["round"], one["reason"]) for one in moves] == [
            ("supply", "reopened", 1, "The forecast changed"),
            ("supply", "passed", 1, None),
            ("demand", "passed", 1, None),
        ]
        assert {one["made_by"]["user_id"] for one in moves} == {c.ana}
        assert {one["plan_version_id"] for one in moves} == {str(id_of(plan))}

        plan_id = str(id_of(plan))
        events = await c.audited(cycle)
        assert [(action, by) for action, by, _ in events] == [
            ("sop_cycle.created", c.ana),
            ("sop_cycle.planned", c.ana),
            ("sop_stage.passed", c.ana),
            ("sop_stage.passed", c.ana),
            ("sop_stage.reopened", c.ana),
        ]
        assert events[2][2] == {"stage": "demand", "round": 1, "plan_version_id": plan_id}
        assert "The forecast changed" not in str(events)

        role = await connect(API, migrated)
        try:
            await role.execute("SELECT set_config('app.tenant_id', $1, false)", str(c.reviews.plans.acme.tenant_id))
            assert await role.fetchval("SELECT count(*) FROM sop.stage_moves") == 3
            for statement in (
                "UPDATE sop.stage_moves SET reason = 'other'",
                "DELETE FROM sop.stage_moves",
                "DELETE FROM sop.cycles",
                "DELETE FROM sop.tasks",
                "UPDATE sop.cycles SET scope = 'other'",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await role.execute(statement)
        finally:
            await role.close()

    with_cycles(migrated, tenants, connect, scenario)


def test_a_cycle_of_another_tenant_is_not_found(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(c: Cycles) -> None:
        cycle, plan = await c.with_plan()
        task = await c.task(cycle)
        other = await new_tenant(tenants, "other")
        before = await c.read(cycle)
        for method, path, body in (
            ("GET", cycle, None),
            ("PUT", f"{cycle}/plan", {"plan_version_id": str(id_of(plan))}),
            ("POST", f"{cycle}/stages/demand:complete", None),
            ("POST", f"{cycle}/stages/demand:reopen", {"reason": "why"}),
            ("POST", f"{cycle}:cancel", None),
            ("POST", f"{task}:complete", None),
        ):
            refused(await c.ask(method, path, body, tenant=other), 404, "sop_cycle_not_found")
        assert (await c.ask("GET", CYCLES, tenant=other)).json()["items"] == []
        assert await c.read(cycle) == before
        [line] = (await c.ask("GET", f"{CYCLES}?status=running")).json()["items"]
        assert (line["id"], line["stage"], line["overdue"]) == (before["id"], "demand", False)
        assert (await c.ask("GET", f"{CYCLES}?status=published")).json()["items"] == []

    with_cycles(migrated, tenants, connect, scenario)
