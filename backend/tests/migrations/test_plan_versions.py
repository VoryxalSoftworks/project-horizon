"""Plan versions over HTTP (issue #29, 05-planning-engine §2), on a migrated throwaway database and the local stack:
the lifecycle, who may move a version, what the database refuses, the run and hierarchy versions it keeps, and the
audit log. Retention's side is in test_projection_retention.py.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from test_backtest_runs import history
from test_demand_snapshots import committed
from test_forecast_runs import ACTOR, AS_OF, manifest
from test_ingestion import new_tenant, runtime
from test_master_data_api import ITEM, PRODUCT, TREE
from test_upload_routes import Api, HeaderIdentity

from horizon.core.db_roles import API, WORKER
from horizon.core.permissions import APPROVER, DEMAND_PLANNER, PLANNING_ADMIN, ROLES, Permission, permissions_for
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.entrypoints.api import create_app
from horizon.modules.forecasting.application import runs

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
VERSIONS = "/v1/plan-versions"
# How a version gets to each state, from its creation.
PATHS = {
    "draft": (),
    "in_review": ("submit",),
    "published": ("submit", "publish"),
    "superseded": ("submit", "publish", "another"),
    "frozen": ("submit", "publish", "freeze"),
}
# 05 §2: every other move is refused.
MOVES = {
    ("draft", "submit"): "in_review",
    ("in_review", "reopen"): "draft",
    ("in_review", "publish"): "published",
    ("published", "freeze"): "frozen",
}


@dataclass
class Plans:
    api: Api
    work: UnitOfWork  # the worker's
    acme: TenantContext
    snapshot_id: uuid.UUID

    async def run(self, scope: str = "default", *, days: int = 0, publish: bool = True) -> str:
        """A completed run of the scope, its published one unless `publish` is false. Without results: a plan version
        only names it."""
        run_id = uuid.uuid4()
        plan = manifest(self.snapshot_id, scope=scope, as_of=AS_OF + timedelta(days=days))
        await runs.register_run(self.work, self.acme, run_id, plan, code_version="test", actor=ACTOR)
        await runs.complete_run(self.work, self.acme, run_id, "0" * 64, actor=ACTOR)
        if publish:
            assert await runs.publish_run(self.work, self.acme, run_id, actor=ACTOR)
        return str(run_id)

    async def ask(self, method: str, path: str, *roles: str, **options: Any) -> httpx.Response:  # noqa: ANN401
        headers = {**self.api.caller(self.acme, roles or (DEMAND_PLANNER, APPROVER)), **options.pop("headers", {})}
        return await self.api.http.request(method, path, headers=headers, **options)

    async def create(self, run_id: str, **options: Any) -> httpx.Response:  # noqa: ANN401
        return await self.ask("POST", VERSIONS, json={"run_id": run_id, "name": "March"}, **options)

    async def made(self, run_id: str, state: str = "draft") -> str:
        """The path of a new version in the state."""
        response = await self.create(run_id)
        assert response.status_code == 201, response.text
        path: str = response.headers["location"]
        for step in PATHS[state]:
            if step == "another":
                await self.made(run_id, "published")
            else:
                moved = await self.move(path, step)
                assert moved.status_code == 200, moved.text
        return path

    async def move(self, path: str, move: str, *roles: str, tag: str | None = None) -> httpx.Response:
        tag = tag or (await self.ask("GET", path)).headers["etag"]
        return await self.ask("POST", f"{path}:{move}", *roles, headers={"If-Match": tag})

    async def status(self, path: str) -> str:
        found: str = (await self.ask("GET", path)).json()["status"]
        return found

    async def audited(self) -> list[tuple[str, str, dict[str, Any]]]:
        """The plan versions' events in order: the action, the version's id and the details."""
        listed = await self.ask("GET", "/v1/audit-events?actor_id=user-1&limit=1000", "tenant-admin")
        assert listed.status_code == 200, listed.text
        found = reversed(listed.json()["items"])
        return [(e["action"], e["target_id"], e["details"]) for e in found if e["target_type"] == "plan_version"]


def with_plans(tenants: list[TenantContext], scenario: Callable[[Plans], Awaitable[None]]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            runtime(WORKER) as (work, _),
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            await scenario(Plans(Api(http, app), work, acme, snapshot.id))

    asyncio.run(main())


def test_a_version_moves_only_along_its_lifecycle(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        for state in PATHS:
            for move in ("submit", "reopen", "publish", "freeze"):
                path = await p.made(await p.run(f"{state}-{move}"), state)
                before = (await p.ask("GET", path)).json()
                recorded = len(await p.audited())
                assert before["status"] == state

                answer = await p.move(path, move)
                now = (await p.ask("GET", path)).json()

                if (state, move) in MOVES:
                    assert (answer.status_code, now["status"]) == (200, MOVES[state, move]), (state, move)
                    assert answer.json() == now
                    assert len(await p.audited()) == recorded + 1
                else:
                    assert (answer.status_code, answer.json()["code"]) == (409, "plan_version_wrong_state")
                    assert now == before
                    assert len(await p.audited()) == recorded

    with_plans(tenants, scenario)


def test_each_move_needs_its_permission(migrated: str, tenants: list[TenantContext]) -> None:
    needs = {
        "create": Permission.CONSENSUS_EDIT,
        "submit": Permission.CONSENSUS_EDIT,
        "reopen": Permission.PLANS_PUBLISH,
        "publish": Permission.PLANS_PUBLISH,
        "freeze": Permission.PLANS_PUBLISH,
    }
    starts = {"submit": "draft", "reopen": "in_review", "publish": "in_review", "freeze": "published"}

    async def scenario(p: Plans) -> None:
        run_id = await p.run()
        for role in sorted(ROLES):
            for move, permission in needs.items():
                if move == "create":
                    body = {"run_id": run_id, "name": "March"}
                    answer = await p.ask("POST", VERSIONS, role, json=body)
                else:
                    answer = await p.move(await p.made(run_id, starts[move]), move, role)
                allowed = permission in permissions_for([role])
                assert (answer.status_code < 300) is allowed, (role, move, answer.text)
                assert allowed or answer.status_code == 403
            assert (await p.ask("GET", VERSIONS, role)).status_code == 200

    with_plans(tenants, scenario)


def test_a_move_from_a_version_no_longer_current_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        path = await p.made(await p.run(), "in_review")
        read = (await p.ask("GET", path)).headers["etag"]
        await p.move(path, "reopen")
        await p.move(path, "submit")  # under review again: the same state, and not what the approver read

        stale = await p.move(path, "publish", tag=read)
        blind = await p.ask("POST", f"{path}:publish")

        assert (stale.status_code, stale.json()["code"]) == (412, "precondition_failed")
        assert (blind.status_code, blind.json()["code"]) == (428, "precondition_required")
        assert await p.status(path) == "in_review"

    with_plans(tenants, scenario)


def test_publishing_supersedes_the_scopes_published_version(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        run_id, other = await p.run(), await p.run("stores")
        elsewhere = await p.made(other, "published")
        frozen = await p.made(run_id, "frozen")
        first = await p.made(run_id, "published")
        second, third = await p.made(run_id, "in_review"), await p.made(run_id, "in_review")

        answers = await asyncio.gather(p.move(second, "publish"), p.move(third, "publish"))

        assert [answer.status_code for answer in answers] == [200, 200]
        assert await p.status(first) == "superseded"
        assert sorted([await p.status(second), await p.status(third)]) == ["published", "superseded"]
        assert (await p.status(frozen), await p.status(elsewhere)) == ("frozen", "published")
        published = (await p.ask("GET", f"{VERSIONS}?scope=default&status=published")).json()["items"]
        assert len(published) == 1

    with_plans(tenants, scenario)


def test_the_database_refuses_what_the_lifecycle_forbids(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(p: Plans) -> None:
        run_id = await p.run()
        published = (await p.made(run_id, "published")).rsplit("/", 1)[1]
        review = (await p.made(run_id, "in_review")).rsplit("/", 1)[1]
        api = await connect(API, migrated)
        try:

            async def refused(statement: str, error: type[Exception], *args: object) -> None:
                with pytest.raises(error):
                    async with api.transaction():
                        await api.execute("SELECT set_config('app.tenant_id', $1, true)", str(p.acme.tenant_id))
                        await api.execute(statement, *args)

            change = "UPDATE planning.plan_versions SET {} WHERE id = $1"
            reopen = "status = 'draft', revision = revision + 1, published_at = NULL, published_by = NULL"
            await refused(change.format(reopen), asyncpg.CheckViolationError, uuid.UUID(published))
            # a second published version of the scope
            publish = "status = 'published', revision = revision + 1, published_at = now(), published_by = 'x'"
            await refused(change.format(publish), asyncpg.UniqueViolationError, uuid.UUID(review))
            same = "status = 'draft'"  # a legal move that keeps the revision
            await refused(change.format(same), asyncpg.CheckViolationError, uuid.UUID(review))
            for column in ("run_id = gen_random_uuid()", "name = 'x'", "version = 9", "scope = 'x'"):
                await refused(change.format(column), asyncpg.InsufficientPrivilegeError, uuid.UUID(published))
            await refused("DELETE FROM planning.plan_versions", asyncpg.InsufficientPrivilegeError)
            await refused("DELETE FROM forecasting.run_pins", asyncpg.InsufficientPrivilegeError)
            born_published = (
                "INSERT INTO planning.plan_versions (tenant_id, id, scope, version, name, run_id, created_by, status) "
                "VALUES ($1, gen_random_uuid(), 'x', 1, 'x', $2, 'x', 'published')"
            )
            await refused(born_published, asyncpg.InsufficientPrivilegeError, p.acme.tenant_id, uuid.UUID(run_id))
            unpinned = (
                "INSERT INTO planning.plan_versions (tenant_id, id, scope, version, name, run_id, created_by) "
                "VALUES ($1, gen_random_uuid(), 'x', 1, 'x', $2, 'x')"
            )
            other = uuid.UUID(await p.run("stores"))
            await refused(unpinned, asyncpg.ForeignKeyViolationError, p.acme.tenant_id, other)
        finally:
            await api.close()

    with_plans(tenants, scenario)


def test_the_database_makes_only_the_lifecycles_moves(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    """Every pair of states as the API's role, past the API's own check."""
    legal = {("in_review", "draft"): ""}
    legal[("draft", "in_review")] = ", submitted_at = now(), submitted_by = 'x'"
    legal[("in_review", "published")] = ", published_at = now(), published_by = 'x'"
    legal[("published", "superseded")] = ", superseded_at = now()"
    legal[("published", "frozen")] = ", frozen_at = now(), frozen_by = 'x'"

    async def scenario(p: Plans) -> None:
        ids = {}
        for state in PATHS:
            path = await p.made(await p.run(state), state)
            ids[state] = uuid.UUID(path.rsplit("/", 1)[1])
        assert (await p.ask("POST", "/v1/items", PLANNING_ADMIN, json=ITEM)).status_code == 201
        assert (await p.ask("POST", PRODUCT, PLANNING_ADMIN, json=TREE)).status_code == 201
        api = await connect(API, migrated)
        try:

            async def attempt(statement: str, *args: object) -> str:
                """What the database says, and nothing kept."""
                transaction = api.transaction()
                await transaction.start()
                try:
                    await api.execute("SELECT set_config('app.tenant_id', $1, true)", str(p.acme.tenant_id))
                    return str(await api.execute(statement, *args))
                except asyncpg.CheckViolationError as error:
                    return str(error)
                finally:
                    await transaction.rollback()

            move = "UPDATE planning.plan_versions SET status = $2, revision = revision + 1{} WHERE id = $1"
            for old, version_id in ids.items():
                for new in PATHS:
                    said = await attempt(move.format(legal.get((old, new), "")), version_id, new)
                    allowed = (old, new) in legal
                    assert said == ("UPDATE 1" if allowed else f"a plan version cannot go from {old} to {new}")

            for rewritten in ("published_by = 'y'", "submitted_at = now()"):
                stamps = f"{legal[('published', 'frozen')]}, {rewritten}"
                assert await attempt(move.format(stamps), ids["published"], "frozen") == "a move records only itself"

            late = (
                "INSERT INTO planning.plan_version_hierarchies "
                "(tenant_id, plan_version_id, hierarchy, version, hierarchy_version_id) "
                "SELECT tenant_id, $1, 'product', 1, id FROM catalog.hierarchy_versions"
            )
            assert await attempt(late, ids["draft"]) == "INSERT 0 1"  # as its creation does
            assert "never changes" in await attempt(late, ids["published"])
        finally:
            await api.close()

    with_plans(tenants, scenario)


def test_a_version_is_made_only_from_the_published_run(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        old, new = await p.run(), await p.run(days=7)
        never = await p.run(publish=False)
        for run_id in (old, never):
            answer = await p.create(run_id)
            assert (answer.status_code, answer.json()["code"]) == (409, "run_not_published")
        unknown = await p.create(str(uuid.uuid4()))
        assert (unknown.status_code, unknown.json()["code"]) == (404, "run_not_found")
        for body in (
            {"run_id": new, "name": " "},
            {"run_id": new, "name": "a\0b"},
            {"run_id": new, "name": "x", "status": "published"},
            {"name": "x"},
        ):
            assert (await p.ask("POST", VERSIONS, json=body)).status_code == 422
        for scope in ("%00", "Default"):
            assert (await p.ask("GET", f"{VERSIONS}?scope={scope}")).status_code == 422
        assert await p.audited() == []

        once = {"Idempotency-Key": "k1"}
        first, again = await p.create(new, headers=once), await p.create(new, headers=once)
        assert first.status_code == again.status_code == 201
        assert first.json() == again.json() and first.headers["location"] == again.headers["location"]
        numbers = [first.json()["version"]]
        numbers += [answer.json()["version"] for answer in await asyncio.gather(*(p.create(new) for _ in range(4)))]
        assert sorted(numbers) == [1, 2, 3, 4, 5]

        pages, cursor = [], ""
        while cursor is not None:
            page = (await p.ask("GET", f"{VERSIONS}?scope=default&limit=2{cursor and f'&cursor={cursor}'}")).json()
            pages += [item["version"] for item in page["items"]]
            cursor = page["next_cursor"]
        assert sorted(pages) == [1, 2, 3, 4, 5] and pages[-1] == 1  # each once, the newest first

    with_plans(tenants, scenario)


def test_a_version_keeps_its_run_and_hierarchy_versions(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        run_id = await p.run()
        bare = await p.made(run_id)
        assert (await p.ask("POST", "/v1/items", PLANNING_ADMIN, json=ITEM)).status_code == 201
        tree = await p.ask("POST", PRODUCT, PLANNING_ADMIN, json=TREE)
        assert tree.status_code == 201, tree.text
        path = await p.made(run_id, "published")
        before = (await p.ask("GET", path)).json()
        assert (before["run_id"], before["hierarchies"]) == (run_id, {"product": 1})

        newer = await p.run(days=7)
        tree = {**TREE, "base_version": 1, "leaves": [{"member_code": "A", "node_code": "GLOBEX"}]}
        assert (await p.ask("POST", PRODUCT, PLANNING_ADMIN, json=tree)).status_code == 201

        assert (await p.ask("GET", path)).json() == before
        assert (await p.ask("GET", bare)).json()["hierarchies"] == {}
        latest = (await p.ask("GET", await p.made(newer))).json()
        assert (latest["run_id"], latest["hierarchies"]) == (newer, {"product": 2})

    with_plans(tenants, scenario)


def test_every_move_is_audited_with_who_made_it(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        run_id = await p.run()
        first = await p.made(run_id, "published")
        second = await p.made(run_id, "in_review")
        for move in ("reopen", "submit", "publish", "freeze"):
            assert (await p.move(second, move)).status_code == 200
        one, two = (path.rsplit("/", 1)[1] for path in (first, second))
        of_one, of_two = {"scope": "default", "version": 1}, {"scope": "default", "version": 2}

        assert await p.audited() == [
            ("plan_version.created", one, {**of_one, "run_id": run_id}),
            ("plan_version.submitted", one, of_one),
            ("plan_version.published", one, of_one),
            ("plan_version.created", two, {**of_two, "run_id": run_id}),
            ("plan_version.submitted", two, of_two),
            ("plan_version.reopened", two, of_two),
            ("plan_version.submitted", two, of_two),
            ("plan_version.superseded", one, {**of_one, "superseded_by": two}),
            ("plan_version.published", two, of_two),
            ("plan_version.frozen", two, of_two),
        ]
        version = (await p.ask("GET", second)).json()
        assert [version[f"{name}_by"] for name in ("created", "submitted", "published", "frozen")] == ["user-1"] * 4

    with_plans(tenants, scenario)
