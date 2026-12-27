"""The demand review of a plan (issue #110, 05-planning-engine §2.1), over HTTP, as `test_plan_versions.py` does.
Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from test_ingestion import new_tenant
from test_plan_versions import Plans, with_plans

from horizon.core.db_roles import ADMIN, API
from horizon.core.permissions import APPROVER, DEMAND_PLANNER, ROLES, VIEWER, Permission, permissions_for
from horizon.core.tenancy import TenantContext

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
SOON = (datetime.now(UTC) + timedelta(days=5)).replace(microsecond=0)


@dataclass
class Reviews:
    """Plans, the members who review them, and their edits as the worker leaves them."""

    plans: Plans
    admin: asyncpg.Connection
    tenants: list[TenantContext]

    async def member(self, name: str, *roles: str, state: str = "active", tenant: TenantContext | None = None) -> str:
        user_id = f"{name}-{uuid.uuid4().hex[:8]}"
        await self.admin.execute(
            "INSERT INTO tenancy.members (tenant_id, id, user_id, email, roles, state, expires_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, CASE WHEN $6 = 'invited' THEN now() + interval '1 day' END)",
            (tenant or self.plans.acme).tenant_id,
            uuid.uuid4(),
            user_id,
            f"{user_id}@example.test",
            list(roles or (APPROVER,)),
            state,
        )
        return user_id

    async def plan(self, state: str = "draft") -> str:
        return await self.plans.made(await self.plans.run(f"s-{uuid.uuid4().hex[:8]}"), state)

    async def edit(self, path: str, status: str = "applied") -> int:
        """The next event of the plan's log."""
        seq: int = await self.admin.fetchval(
            "INSERT INTO planning.adjustments (tenant_id, id, plan_version_id, seq, base_seq, operation, value, scope, "
            "first_period, last_period, reason, created_by, rule) "
            "SELECT $1, gen_random_uuid(), $2, n, n - 1, 'delta', 1, '[]', '2026-01-05', '2026-01-05', 'why', 'u', "
            "'proportional' FROM (SELECT coalesce(max(seq), 0) + 1 AS n FROM planning.adjustments "
            "WHERE plan_version_id = $2) s RETURNING seq",
            self.plans.acme.tenant_id,
            id_of(path),
        )
        if status != "pending":
            await self.admin.execute(
                "UPDATE planning.adjustments SET status = $3, series = 1, delta = 1, basis = 'consensus', "
                "shares = '{}', ended_at = now() WHERE plan_version_id = $1 AND seq = $2",
                id_of(path),
                seq,
                status,
            )
        return seq

    async def set(self, path: str, owners: Sequence[str], due: datetime | str = SOON, *roles: str) -> httpx.Response:
        due_at = due if isinstance(due, str) else due.isoformat()
        body = {"owners": list(owners), "due_at": due_at}
        return await self.plans.ask("PUT", f"{path}/demand-review", *(roles or (DEMAND_PLANNER,)), json=body)

    async def read(self, path: str) -> dict[str, Any]:
        found = await self.plans.ask("GET", f"{path}/demand-review", VIEWER)
        assert found.status_code == 200, found.text
        return found.json()  # type: ignore[no-any-return]

    async def sign(
        self, path: str, user: str, seq: int | None = None, *roles: str, tag: str | None = None
    ) -> httpx.Response:
        if seq is None:
            seq = (await self.read(path))["seq"]
        tag = tag or (await self.plans.ask("GET", path)).headers["etag"]
        headers = {"If-Match": tag, "x-test-user": user}
        url = f"{path}/demand-review:sign-off"
        return await self.plans.ask("POST", url, *(roles or (APPROVER,)), json={"seq": seq}, headers=headers)

    async def signed(self, path: str) -> set[str]:
        """Whose sign-offs count now."""
        return {owner["user_id"] for owner in (await self.read(path))["owners"] if owner["signed_at"]}

    async def audited(self, path: str) -> list[tuple[str, str, dict[str, Any]]]:
        """The events of the plan after its creation, in order: the action, who, and the details but the plan's."""
        url = f"/v1/audit-events?target_id={id_of(path)}&limit=1000"
        listed = (await self.plans.ask("GET", url, "tenant-admin")).json()["items"]
        found = [(e["action"], e["actor_id"], e["details"]) for e in reversed(listed)]
        return [(a, by, {k: v for k, v in d.items() if k not in ("scope", "version")}) for a, by, d in found[1:]]

    async def deadlines(self, path: str) -> list[datetime]:
        """Those that the audit log has."""
        return [datetime.fromisoformat(d["due_at"]) for _, _, d in await self.audited(path) if "due_at" in d]


def id_of(path: str) -> uuid.UUID:
    return uuid.UUID(path.rsplit("/", 1)[1])


def refused(answer: httpx.Response, status: int, code: str) -> None:
    assert (answer.status_code, answer.json()["code"]) == (status, code), answer.text


def with_reviews(
    database: str, tenants: list[TenantContext], connect: Connect, scenario: Callable[[Reviews], Awaitable[None]]
) -> None:
    async def main(plans: Plans) -> None:
        admin = await connect(ADMIN, database)
        try:
            await scenario(Reviews(plans, admin, tenants))
        finally:
            await admin.close()

    with_plans(tenants, main)


def test_a_draft_gets_owners_and_a_deadline(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia = await r.member("ana"), await r.member("bia", APPROVER, DEMAND_PLANNER)
        path = await r.plan()
        refused(await r.plans.ask("GET", f"{path}/demand-review"), 404, "demand_review_not_found")

        made = await r.set(path, [bia, ana, ana])

        assert made.status_code == 200, made.text
        found = await r.read(path)
        assert made.json() == found
        assert [owner["user_id"] for owner in found["owners"]] == [ana, bia]
        assert [owner["email"] for owner in found["owners"]] == [f"{ana}@example.test", f"{bia}@example.test"]
        assert [owner["signed_at"] for owner in found["owners"]] == [None, None]
        assert datetime.fromisoformat(found["due_at"]) == SOON and found["overdue"] is False
        assert (found["plan_status"], found["round"], found["seq"]) == ("draft", 1, 0)
        assert found["set_by"]["user_id"] == "user-1"

        assert (await r.set(path, [ana, bia])).json() == found  # the same again changes nothing
        assert await r.audited(path) == [
            ("demand_review.set", "user-1", {"round": 1, "owners": 2, "due_at": SOON.isoformat()})
        ]

        for body in (
            {"owners": [], "due_at": SOON.isoformat()},
            {"owners": [f"u{n}" for n in range(11)], "due_at": SOON.isoformat()},
            {"owners": ["a\0b"], "due_at": SOON.isoformat()},
            {"owners": [ana], "due_at": "2030-01-01T00:00:00"},  # of no time zone
            {"owners": [ana]},
        ):
            answer = await r.plans.ask("PUT", f"{path}/demand-review", DEMAND_PLANNER, json=body)
            refused(answer, 422, "validation_failed")
        for due in ("2020-01-01T00:00:00Z", "9999-12-31T23:59:59-14:00", "0001-01-01T00:00:00+14:00"):
            refused(await r.set(path, [ana], due), 422, "invalid_demand_review")
        refused(await r.set(f"/v1/plan-versions/{uuid.uuid4()}", [ana]), 404, "plan_version_not_found")
        for state in ("in_review", "published", "superseded", "frozen"):
            refused(await r.set(await r.plan(state), [ana]), 409, "plan_version_wrong_state")
        assert await r.read(path) == found

    with_reviews(migrated, tenants, connect, scenario)


def test_only_members_who_can_approve_are_owners(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(r: Reviews) -> None:
        ana, path = await r.member("ana"), await r.plan()
        other = await new_tenant(tenants, "other")
        wrong = [
            await r.member("elsewhere", tenant=other),
            await r.member("invited", state="invited"),
            await r.member("disabled", state="disabled"),
            await r.member("planner", DEMAND_PLANNER),
            "nobody",
        ]
        said = set()
        for user in wrong:
            answer = await r.set(path, [ana, user])
            refused(answer, 422, "unknown_review_owner")
            said.add(answer.json()["detail"])
        assert len(said) == 1  # it does not say which of them it is
        refused(await r.plans.ask("GET", f"{path}/demand-review"), 404, "demand_review_not_found")

    with_reviews(migrated, tenants, connect, scenario)


def test_each_route_needs_its_permission(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia, path = await r.member("ana"), await r.member("bia"), await r.plan()
        assert (await r.set(path, [ana, bia])).status_code == 200
        for role in sorted(ROLES):
            holds = permissions_for([role])
            answers = {
                Permission.CONSENSUS_EDIT: await r.set(path, [ana, bia], SOON, role),
                Permission.STAGES_APPROVE: await r.sign(path, ana, 0, role),
                Permission.DATA_READ: await r.plans.ask("GET", f"{path}/demand-review", role),
            }
            for permission, answer in answers.items():
                assert answer.status_code == (200 if permission in holds else 403), (role, permission, answer.text)

    with_reviews(migrated, tenants, connect, scenario)


def test_the_last_sign_off_sends_the_plan_to_review(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia, path = await r.member("ana"), await r.member("bia"), await r.plan()
        seq = await r.edit(path)
        await r.set(path, [ana, bia])

        first = await r.sign(path, ana)
        assert first.status_code == 200, first.text
        assert first.json()["plan_status"] == await r.plans.status(path) == "draft"
        assert await r.signed(path) == {ana}
        again = await r.sign(path, ana)  # changes nothing, and does not count for bia
        assert again.json() == first.json()

        last = await r.sign(path, bia)
        assert last.status_code == 200, last.text
        assert last.json()["plan_status"] == await r.plans.status(path) == "in_review"
        assert await r.signed(path) == {ana, bia}
        version = await r.plans.ask("GET", path)
        assert version.json()["submitted_by"] == bia and version.headers["etag"] == last.headers["etag"]

        assert await r.audited(path) == [
            ("demand_review.set", "user-1", {"round": 1, "owners": 2, "due_at": SOON.isoformat()}),
            ("demand_review.signed_off", ana, {"round": 1, "seq": seq}),
            ("demand_review.signed_off", bia, {"round": 1, "seq": seq}),
            ("plan_version.submitted", bia, {}),
        ]
        refused(await r.sign(path, ana), 409, "plan_version_wrong_state")
        refused(await r.set(path, [ana]), 409, "plan_version_wrong_state")
        assert (await r.plans.move(path, "publish")).status_code == 200
        found = await r.read(path)
        assert found["plan_status"] == "published" and all(owner["signed_at"] for owner in found["owners"])

    with_reviews(migrated, tenants, connect, scenario)


def test_two_owners_sign_at_once(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(r: Reviews) -> None:
        owners = [await r.member(f"o{n}") for n in range(4)]
        for _ in range(3):
            path = await r.plan()
            await r.set(path, owners)
            tag = (await r.plans.ask("GET", path)).headers["etag"]
            answers = await asyncio.gather(*(r.sign(path, owner, 0, tag=tag) for owner in owners))
            assert [answer.status_code for answer in answers] == [200] * 4
            assert sorted(answer.json()["plan_status"] for answer in answers) == ["draft"] * 3 + ["in_review"]
            actions = [action for action, _, _ in await r.audited(path)]
            assert actions.count("plan_version.submitted") == 1 and actions[-1] == "plan_version.submitted"

    with_reviews(migrated, tenants, connect, scenario)


def test_owners_change_while_the_last_one_signs(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia, caio = await r.member("ana"), await r.member("bia"), await r.member("caio")
        for _ in range(8):
            path = await r.plan()
            await r.set(path, [ana, bia])
            await r.sign(path, ana, 0)
            tag = (await r.plans.ask("GET", path)).headers["etag"]
            signed, changed = await asyncio.gather(r.sign(path, bia, 0, tag=tag), r.set(path, [bia, caio]))

            assert signed.status_code == 200, signed.text
            found = await r.read(path)
            if changed.status_code == 200:  # it came first: caio has yet to sign
                assert (found["plan_status"], found["round"]) == ("draft", 2)
                assert await r.signed(path) == {bia}
            else:
                refused(changed, 409, "plan_version_wrong_state")
                assert (found["plan_status"], found["round"]) == ("in_review", 1)
                assert await r.signed(path) == {ana, bia}

    with_reviews(migrated, tenants, connect, scenario)


def test_an_edit_makes_earlier_sign_offs_stop_counting(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia, path = await r.member("ana"), await r.member("bia"), await r.plan()
        await r.set(path, [ana, bia])
        assert (await r.sign(path, ana)).status_code == 200
        seq = await r.edit(path)

        assert await r.signed(path) == set()
        assert (await r.sign(path, bia)).json()["plan_status"] == "draft"  # ana has not seen the edit
        assert await r.signed(path) == {bia}
        assert (await r.sign(path, ana)).json()["plan_status"] == "in_review"
        signed = [details["seq"] for action, _, details in await r.audited(path) if action.endswith("signed_off")]
        assert signed == [0, seq, seq]

    with_reviews(migrated, tenants, connect, scenario)


def test_a_stale_sign_off_is_refused(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(r: Reviews) -> None:
        ana, path = await r.member("ana"), await r.plan()
        await r.set(path, [ana])
        seq = await r.edit(path)
        for wrong in (seq - 1, seq + 1):
            refused(await r.sign(path, ana, wrong), 409, "demand_review_stale")
        refused(await r.sign(path, ana, seq, tag='"99"'), 412, "precondition_failed")
        url = f"{path}/demand-review:sign-off"
        refused(await r.plans.ask("POST", url, APPROVER, json={"seq": seq}), 428, "precondition_required")

        await r.edit(path, "pending")
        waiting = await r.sign(path, ana)
        refused(waiting, 409, "adjustments_pending")
        assert "retry-after" in waiting.headers
        assert await r.signed(path) == set() and await r.plans.status(path) == "draft"

    with_reviews(migrated, tenants, connect, scenario)


def test_only_an_owner_signs(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia, path = await r.member("ana"), await r.member("bia"), await r.plan()
        refused(await r.sign(path, ana, 0), 404, "demand_review_not_found")
        await r.set(path, [ana])
        refused(await r.sign(path, bia), 403, "forbidden")
        assert await r.signed(path) == set()

    with_reviews(migrated, tenants, connect, scenario)


def test_changing_the_owners_starts_a_new_round(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia, caio = await r.member("ana"), await r.member("bia"), await r.member("caio")
        path = await r.plan()
        await r.set(path, [ana, bia])
        await r.sign(path, ana)

        changed = (await r.set(path, [ana])).json()  # without the one who had not signed
        assert (changed["round"], changed["plan_status"]) == (2, "draft") and await r.signed(path) == set()
        assert (await r.set(path, [ana, bia])).json()["round"] == 3
        assert await r.signed(path) == set()  # what was signed in the first round is of the first round
        assert (await r.set(path, [ana, caio])).json()["round"] == 4
        refused(await r.sign(path, bia), 403, "forbidden")
        await r.sign(path, caio)
        assert (await r.sign(path, ana)).json()["plan_status"] == "in_review"

    with_reviews(migrated, tenants, connect, scenario)


def test_changing_the_deadline_keeps_the_sign_offs(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia, path = await r.member("ana"), await r.member("bia"), await r.plan()
        await r.set(path, [ana, bia])
        await r.sign(path, ana)
        later = SOON + timedelta(days=2)
        changed = (await r.set(path, [ana, bia], later)).json()
        assert (changed["round"], datetime.fromisoformat(changed["due_at"])) == (1, later)
        assert await r.signed(path) == {ana}
        assert await r.deadlines(path) == [SOON, later]

        await r.admin.execute("UPDATE tenancy.members SET state = 'disabled' WHERE user_id = $1", bia)
        assert (await r.set(path, [ana, bia], later)).json()["round"] == 1  # the same owners are not asked for again
        assert (await r.set(path, [ana, bia], SOON)).status_code == 200
        refused(await r.set(path, [bia]), 422, "unknown_review_owner")
        assert await r.signed(path) == {ana}

    with_reviews(migrated, tenants, connect, scenario)


def test_a_review_past_its_deadline_is_overdue_and_can_be_signed(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia, path = await r.member("ana"), await r.member("bia"), await r.plan()
        await r.set(path, [ana, bia])
        past = "UPDATE planning.demand_reviews SET due_at = now() - interval '1 hour' WHERE plan_version_id = $1"
        await r.admin.execute(past, id_of(path))
        found = await r.read(path)
        assert found["overdue"] is True

        replaced = await r.set(path, [ana], found["due_at"])  # who is away is replaced, and the delay stays in sight
        assert replaced.status_code == 200 and replaced.json()["overdue"] is True
        signed = (await r.sign(path, ana)).json()
        assert (signed["plan_status"], signed["overdue"]) == ("in_review", False)
        assert signed["owners"][0]["signed_at"] > signed["due_at"]

    with_reviews(migrated, tenants, connect, scenario)


def test_a_plan_with_a_review_is_not_submitted_directly(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia, path = await r.member("ana"), await r.member("bia"), await r.plan()
        await r.set(path, [ana, bia])
        await r.sign(path, ana)
        refused(await r.plans.move(path, "submit"), 409, "demand_review_open")
        assert await r.plans.status(path) == "draft"
        assert (await r.plans.move(await r.plan(), "submit")).status_code == 200  # one without a review

    with_reviews(migrated, tenants, connect, scenario)


def test_a_reopened_plan_is_signed_again(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario(r: Reviews) -> None:
        ana, path = await r.member("ana"), await r.plan()
        await r.set(path, [ana])
        before = (await r.plans.ask("GET", path)).headers["etag"]
        await r.sign(path, ana)
        assert (await r.plans.move(path, "reopen")).status_code == 200

        found = await r.read(path)
        assert (found["plan_status"], found["round"]) == ("draft", 2)
        assert [(owner["user_id"], owner["signed_at"]) for owner in found["owners"]] == [(ana, None)]
        refused(await r.plans.move(path, "submit"), 409, "demand_review_open")
        refused(await r.sign(path, ana, 0, tag=before), 412, "precondition_failed")
        assert (await r.sign(path, ana)).json()["plan_status"] == "in_review"

    with_reviews(migrated, tenants, connect, scenario)


def test_a_sign_off_is_recorded_and_never_changes(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(r: Reviews) -> None:
        ana, bia, path = await r.member("ana"), await r.member("bia"), await r.plan()
        await r.set(path, [ana, bia])
        await r.sign(path, ana)
        await r.edit(path)
        await r.set(path, [ana])
        await r.sign(path, ana)
        kept = "SELECT round, seq, user_id FROM planning.demand_review_sign_offs WHERE plan_version_id = $1 ORDER BY 1"
        assert [tuple(row) for row in await r.admin.fetch(kept, id_of(path))] == [(1, 0, ana), (2, 1, ana)]

        api = await connect(API, migrated)
        try:

            async def attempt(statement: str, error: type[Exception], *args: object) -> None:
                with pytest.raises(error):
                    async with api.transaction():
                        await api.execute("SELECT set_config('app.tenant_id', $1, true)", str(r.plans.acme.tenant_id))
                        await api.execute(statement, *args)

            for table in ("demand_review_sign_offs", "demand_review_owners"):
                for statement in (f"DELETE FROM planning.{table}", f"UPDATE planning.{table} SET round = 9"):  # noqa: S608
                    await attempt(statement, asyncpg.InsufficientPrivilegeError)
            await attempt("DELETE FROM planning.demand_reviews", asyncpg.InsufficientPrivilegeError)
            of = "(tenant_id, plan_version_id, round, seq, user_id)"
            forged = f"INSERT INTO planning.demand_review_sign_offs {of} VALUES ($1, $2, 2, 1, $3)"  # noqa: S608
            args = (r.plans.acme.tenant_id, id_of(path), bia)  # an owner of the first round only
            await attempt(forged, asyncpg.ForeignKeyViolationError, *args)
            backdated = (
                "INSERT INTO planning.demand_review_sign_offs (tenant_id, plan_version_id, round, seq, user_id, "
                "signed_at) VALUES ($1, $2, 2, 0, $3, now() - interval '9 days')"
            )
            await attempt(backdated, asyncpg.InsufficientPrivilegeError, *args)
        finally:
            await api.close()

    with_reviews(migrated, tenants, connect, scenario)
