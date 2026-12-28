"""Comments on a plan (issue #108, 05-planning-engine §5.7), through the API and the worker, on the plans of
`test_plan_adjustments.py`. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Sequence
from typing import Any

import asyncpg
import httpx
import pytest
from alembic import command
from local_database import connect_as
from test_migrations import alembic_config
from test_notifications import WEB, Outbox
from test_plan_adjustments import PLANNER, Plan, Run, grid, levels, refused
from test_plan_copies import copied, planned
from test_plan_grid import HORIZON, WEEKS, Grid

from horizon.core.db_roles import ADMIN, WORKER
from horizon.core.http.identity import RequestIdentity
from horizon.core.permissions import MATRIX, Permission
from horizon.core.workflows.outbox_dispatch import deliver_event
from horizon.modules.notifications import api as notifications
from horizon.modules.notifications.application import delivery
from horizon.modules.planning.application import comments as service

__all__ = ["grid"]  # the fixture
pytestmark = [pytest.mark.integration, pytest.mark.slow]

I0, L0 = ("product", 1, ["I0"]), ("location", 1, ["L0"])
WORDS = "the words of a person"  # in no log, event, audit detail, notice or mail


class People:
    """The members of acme, and comments as they write them."""

    def __init__(self, plan: Plan) -> None:
        self.plan, self.grid = plan, plan.grid

    async def member(
        self,
        user: str,
        role: str = "viewer",
        *,
        state: str = "active",
        email: str | None = "",
        tenant: Any = None,  # noqa: ANN401
    ) -> str:
        user_id = f"{user}-{uuid.uuid4().hex[:8]}"
        await self.grid.admin.execute(
            "INSERT INTO tenancy.members (tenant_id, id, user_id, email, roles, state, expires_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, CASE WHEN $6 = 'invited' THEN now() + interval '1 day' END)",
            (tenant or self.grid.acme).tenant_id,
            uuid.uuid4(),
            user_id,
            f"{user_id}@example.test" if email == "" else email,
            [role],
            state,
        )
        return user_id

    async def ask(
        self,
        method: str,
        path: str,
        user: str = "user-1",
        *roles: str,
        tenant: Any = None,
        key: str = "",
        **options: Any,  # noqa: ANN401
    ) -> httpx.Response:
        g = self.grid
        headers = g.api.caller(tenant or g.acme, roles or (PLANNER,)) | {"x-test-user": user}
        headers |= {"Idempotency-Key": key} if key else {}
        url = f"/v1/plan-versions/{self.plan.id}/{path}"
        return await g.api.http.request(method, url, headers=headers, **options)

    async def write(self, text: str = WORDS, user: str = "user-1", *roles: str, key: str = "", **body: Any) -> str:  # noqa: ANN401
        body = body or {"cell": cell(I0)}
        made = await self.ask("POST", "comments", user, *roles, key=key, json={"text": text, **body})
        assert made.status_code == 201 and set(made.json()) == {"id"}, made.text
        return str(made.json()["id"])

    async def read(self, **body: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        found = await self.ask("POST", "comments:query", "user-1", "viewer", json=body)
        assert found.status_code == 200, found.text
        return found.json()["items"]  # type: ignore[no-any-return]

    async def replies(self, comment: str) -> list[dict[str, Any]]:
        found = await self.ask("GET", f"comments/{comment}/replies", "user-1", "viewer")
        assert found.status_code == 200, found.text
        return found.json()["items"]  # type: ignore[no-any-return]

    async def deliver(self, times: int = 1) -> None:
        """What waits in the outbox about this plan, `times` times each."""
        g = self.grid
        waiting = await g.admin.fetch(
            "SELECT event_id FROM core.outbox WHERE topic = $1 AND payload ->> 'plan_version_id' = $2 "
            "AND dispatched_at IS NULL ORDER BY created_at",
            service.ADDED_TOPIC,
            self.plan.id,
        )
        for row in waiting:
            for _ in range(times):
                await g.admin.execute(
                    "UPDATE core.outbox SET dispatched_at = NULL WHERE event_id = $1", row["event_id"]
                )
                assert await deliver_event(g.work, g.acme, row["event_id"], notifications.consumers(g.work))

    async def told(self) -> set[tuple[str, str, str]]:
        """Who was told, how, and of which comment."""
        rows = await self.grid.admin.fetch(
            "SELECT user_id, kind, comment_id FROM notifications.notices WHERE plan_version_id = $1",
            uuid.UUID(self.plan.id),
        )
        assert len(rows) == len({tuple(row) for row in rows})
        return {(row["user_id"], row["kind"], str(row["comment_id"])) for row in rows}


def cell(*scope: Any, **periods: str) -> dict[str, Any]:  # noqa: ANN401
    return {"scope": levels(*scope), **periods}


def ids(found: Sequence[dict[str, Any]]) -> list[str]:
    return [one["id"] for one in found]


def test_a_comment_is_on_a_cell_or_an_edit(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        edit = await plan.edit("scale", 2, I0)
        on_cell = await p.write("On a cell", cell=cell(I0, first=WEEKS[1].isoformat(), last=WEEKS[2].isoformat()))
        on_edit = await p.write("On an edit", adjustment_id=edit["id"])
        whole = await p.write("  On everything  ", cell=cell())
        answer = await p.write("An answer", "user-2", "contributor", reply_to=on_cell)
        found = await p.read()
        assert ids(found) == [whole, on_edit, on_cell]  # the newest first, without the replies
        assert [one["text"] for one in found] == ["On everything", "On an edit", "On a cell"]
        assert [one["replies"] for one in found] == [0, 0, 1]
        assert found[1]["adjustment_id"] == edit["id"] and found[1]["cell"] is None
        assert found[2]["cell"] == {
            **{"scope": levels(I0), "first": WEEKS[1].isoformat(), "last": WEEKS[2].isoformat()},
            "demand_type": None,
        }
        (reply,) = await p.replies(on_cell)
        assert (reply["id"], reply["reply_to"], reply["author"]["user_id"]) == (answer, on_cell, "user-2")
        assert ids(await p.read(adjustment_id=edit["id"])) == [on_edit]
        assert ids(await p.read(cell=cell(I0))) == [on_cell]
        assert await p.read(cell=cell(I0, first=WEEKS[3].isoformat())) == []

        first = (await p.ask("POST", "comments:query", json={"limit": 2})).json()
        rest = (await p.ask("POST", "comments:query", json={"limit": 2, "cursor": first["next_cursor"]})).json()
        assert ids(first["items"] + rest["items"]) == [whole, on_edit, on_cell] and rest["next_cursor"] is None

        other = await planned(g)  # what is of one plan version is of no other
        elsewhere = People(other)
        for body, status, code in (
            ({}, 422, "invalid_comment"),
            ({"cell": cell(I0), "adjustment_id": edit["id"]}, 422, "invalid_comment"),
            ({"adjustment_id": edit["id"]}, 404, "adjustment_not_found"),
            ({"reply_to": on_cell}, 404, "comment_not_found"),
            ({"cell": cell(("product", 9, ["X"]))}, 422, "validation_failed"),
            ({"cell": cell(I0, first="1999-01-01", last="1999-02-01")}, 422, "invalid_comment"),
        ):
            refused(await elsewhere.ask("POST", "comments", json={"text": WORDS, **body}), status, code)
        refused(await p.ask("POST", "comments", json={"text": WORDS, "reply_to": answer}), 422, "invalid_comment")
        refused(await elsewhere.ask("GET", f"comments/{on_cell}/replies"), 404, "comment_not_found")
        refused(await elsewhere.ask("DELETE", f"comments/{on_cell}"), 404, "comment_not_found")
        for text in ("", "   ", "x" * 2001, "a\x00b"):
            answer_ = await p.ask("POST", "comments", json={"text": text, "cell": cell(I0)})
            refused(answer_, 422, "validation_failed")
        assert await elsewhere.read() == []

        # In any state of the plan, and it changes nothing of it.
        headers = g.api.caller(g.acme, (PLANNER,)) | {"If-Match": "*"}
        assert (await g.api.http.post(f"/v1/plan-versions/{plan.id}:submit", headers=headers)).status_code == 200
        await p.write("In review", cell=cell())
        await plan.check(("product", 1))

    grid(scenario)


def test_one_comment_is_read(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        ana = await p.member("ana")

        async def one(comment: str, *roles: str) -> httpx.Response:
            return await p.ask("GET", f"comments/{comment}", "user-1", *(roles or ("viewer",)))

        thread = await p.write(f"{WORDS} @[1]", mentions=[ana], cell=cell(I0))
        answer = await p.write(WORDS, reply_to=thread)
        # As the lists have them; a reply names the comment that says what it is on.
        assert (await one(thread)).json() == (await p.read())[0]
        assert (await one(answer)).json() == (await p.replies(thread))[0]
        assert (await one(answer)).json()["reply_to"] == thread
        refused(await one(str(uuid.uuid4())), 404, "comment_not_found")

        # One that was deleted is there, without its words, for as long as something replies to it.
        assert (await p.ask("DELETE", f"comments/{thread}")).status_code == 204
        left = (await one(thread)).json()
        assert (left["text"], left["mentions"], left["replies"]) == (None, [], 1)
        assert (await p.ask("DELETE", f"comments/{answer}")).status_code == 204
        for gone in (thread, answer):
            refused(await one(gone), 404, "comment_not_found")

    grid(scenario)


def test_a_cell_is_the_same_by_any_path(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        made = await p.write(cell=cell(L0, ("product", 3, ["PR3-0"]), I0, ("product", 2, ["PR2-0", "PR2-1"])))
        for same in ((I0, L0), (("product", 8, ["PR8-0"]), L0, I0), (I0, L0, ("location", 2, ["LO2-0"]), I0)):
            assert ids(await p.read(cell=cell(*same))) == [made], same
        for other in ((I0,), (L0,), (I0, ("location", 1, ["L1"])), (I0, L0, ("channel", 1, ["H0"])), ()):
            assert await p.read(cell=cell(*other)) == [], other
        # A filter that says more is another cell, and one that nothing passes is none.
        partly = ("product", 2, ["PR2-0"])
        wide = ("product", 3, ["PR3-0", "PR3-1"])
        assert ids(await p.read(cell=cell(partly, wide, L0))) == []
        body = {"text": WORDS, "cell": cell(I0, ("product", 1, ["I1"]))}
        refused(await p.ask("POST", "comments", json=body), 422, "invalid_comment")

    grid(scenario)


def test_the_grid_says_where_the_comments_are(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        week = {"first": WEEKS[1].isoformat(), "last": WEEKS[1].isoformat()}
        thread = await p.write(cell=cell(I0, **week))
        await p.write("An answer", reply_to=thread)
        await p.write(cell=cell(I0, first=WEEKS[1].isoformat(), last=WEEKS[2].isoformat()))
        gone = await p.write(cell=cell(I0, **week))
        assert (await p.ask("DELETE", f"comments/{gone}")).status_code == 204
        await p.write(cell=cell(I0, L0, **week))  # inside the cell: not on it
        await p.write(cell=cell(("product", 2, [None]), **week))

        async def shown(codes: list[str | None], *rows: tuple[str, int], **body: Any) -> dict[str | None, list[int]]:  # noqa: ANN401
            sent = {"rows": [{"hierarchy": name, "level": level} for name, level in rows], "codes": codes, **body}
            found = await p.ask("POST", "grid:comments", "user-1", "viewer", json=sent)
            assert found.status_code == 200, found.text
            return {row["code"]: row["comments"] for row in found.json()["rows"]}

        none = [0] * HORIZON
        assert await shown(["I0", "I1"], ("product", 1)) == {"I0": [0, 2, 1, *none[3:]]}
        # The same cell inside the rows above it.
        inside = await shown(["I0"], ("product", 3), ("product", 1), parents=["PR3-0"])
        assert inside == {"I0": [0, 2, 1, *none[3:]]}
        assert await shown(["L0"], ("product", 1), ("location", 1), parents=["I0"]) == {"L0": [0, 1, *none[2:]]}
        assert await shown([None], ("product", 2)) == {None: [0, 1, *none[2:]]}
        months = await shown(["I0"], ("product", 1), bucket="month")
        assert max(months["I0"]) == 2 and await shown(["I1"], ("product", 1)) == {}

    grid(scenario)


def test_who_reads_writes_and_deletes(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        writers = {role for role, granted in MATRIX.items() if Permission.COMMENTS_WRITE in granted}
        assert writers == {"contributor", "demand-planner", "supply-planner", "planning-admin", "approver"}
        made = {role: await p.write(WORDS, f"{role}-user", role) for role in sorted(writers)}
        for role in ("viewer", "tenant-admin"):
            refused(await p.ask("POST", "comments", "x", role, json={"text": "x", "cell": cell()}), 403, "forbidden")
            refused(await p.ask("GET", "people", "x", role, params={"q": "an"}), 403, "forbidden")
            assert len((await p.ask("POST", "comments:query", "x", role, json={})).json()["items"]) == len(writers)

        # Nobody but its author deletes a comment, and a tenant admin.
        mine, theirs, *_ = made.values()
        author = "approver-user"
        for user, role in ((author, "demand-planner"), ("another", "contributor"), ("another", "planning-admin")):
            refused(await p.ask("DELETE", f"comments/{theirs}", user, role), 403, "forbidden")
        assert (await p.ask("DELETE", f"comments/{mine}", author, "viewer")).status_code == 204
        assert (await p.ask("DELETE", f"comments/{theirs}", "boss", "tenant-admin")).status_code == 204
        for gone in (mine, theirs):
            refused(await p.ask("DELETE", f"comments/{gone}", "boss", "tenant-admin"), 404, "comment_not_found")

        # An API key does none of it, whatever it was given.
        monkeypatch.setattr(RequestIdentity, "is_key", property(lambda _: True))
        left = made["demand-planner"]
        for method, path, body in (
            ("POST", "comments", {"text": "x", "cell": cell()}),
            ("POST", "comments:query", {}),
            ("POST", "grid:comments", {"rows": [{"hierarchy": "product", "level": 1}], "codes": ["I0"]}),
            ("GET", f"comments/{left}/replies", None),
            ("DELETE", f"comments/{left}", None),
            ("GET", "people?q=an", None),
        ):
            refused(await p.ask(method, path, "demand-planner-user", json=body), 403, "forbidden")

    grid(scenario)


def test_no_comment_crosses_tenants(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        made = await p.write()
        for method, path, body in (
            ("POST", "comments", {"text": "x", "cell": cell()}),
            ("POST", "comments", {"text": "x", "reply_to": made}),
            ("POST", "comments:query", {}),
            ("GET", f"comments/{made}", None),
            ("GET", f"comments/{made}/replies", None),
            ("DELETE", f"comments/{made}", None),
            ("GET", "people?q=an", None),
        ):
            answer = await p.ask(method, path, "user-1", PLANNER, "tenant-admin", tenant=g.other, json=body)
            refused(answer, 404, "plan_version_not_found")
        # Not even the database lets another tenant's row point here.
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await g.admin.execute(
                "INSERT INTO planning.comments (tenant_id, id, plan_version_id, root_id, body, created_by) "
                "VALUES ($1, $2, $3, $4, 'x', 'x')",
                *(g.other.tenant_id, uuid.uuid4(), uuid.UUID(plan.id), uuid.UUID(made)),
            )
        assert ids(await p.read()) == [made]

    grid(scenario)


def test_only_members_who_see_the_plan_are_mentioned(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        ana, unlisted = await p.member("ana"), await p.member("federated", email=None)
        away = [
            await p.member("invited", state="invited"),
            await p.member("disabled", state="disabled"),
            await p.member("theirs", tenant=g.other),
            "nobody",
        ]
        answers = set()
        for user in away:
            body = {"text": "See @[1]", "mentions": [user], "cell": cell()}
            found = refused(await p.ask("POST", "comments", json=body), 422, "unknown_mention")
            answers.add((found["title"], found["detail"]))
        assert len(answers) == 1  # a member of another tenant is as unknown as nobody
        for text, mentions in (
            ("No place", [ana]),
            ("@[1] and @[2]", [ana]),
            ("@[1] @[2]", [ana, ana]),
            ("@[2]", [ana]),
        ):
            body = {"text": text, "mentions": mentions, "cell": cell()}
            refused(await p.ask("POST", "comments", json=body), 422, "invalid_comment")
        body = {"text": "x", "mentions": [str(n) for n in range(11)], "cell": cell()}
        refused(await p.ask("POST", "comments", json=body), 422, "validation_failed")
        assert await p.read() == []

        made = await p.write("@[2], ask @[1]: @[2]", mentions=[ana, unlisted], cell=cell())
        (found,) = await p.read()
        assert (found["id"], found["text"]) == (made, "@[2], ask @[1]: @[2]")
        assert found["mentions"] == [
            {"place": 1, "user_id": ana, "email": f"{ana}@example.test"},
            {"place": 2, "user_id": unlisted, "email": None},
        ]
        row = await g.admin.fetchrow("SELECT * FROM planning.comments WHERE id = $1", uuid.UUID(made))
        assert ana not in str(row)  # the text holds the place only

        async def people(start: str) -> list[str]:
            answer = await p.ask("GET", "people", params={"q": start})
            assert answer.status_code == 200, answer.text
            return [one["user_id"] for one in answer.json()["items"]]

        assert await people(ana[:9].upper()) == [ana]
        for user in away[:3]:
            assert await people(user) == []
        assert await people("%%") == [] and await people("__") == []
        assert await people("  ") == [] and await people(" a") == []  # too little to look for
        for short in ("a", "an\x00"):
            refused(await p.ask("GET", "people", params={"q": short}), 422, "validation_failed")
        for n in range(12):
            await p.member(f"zz{n:02d}")
        assert [one[:4] for one in await people("zz")] == [f"zz{n:02d}" for n in range(10)]

    grid(scenario)


def test_people_who_may_approve(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        p = People(await planned(g))
        for n in range(12):  # a page of others, all before the approvers
            await p.member(f"zz{n:02d}", "demand-planner")
        other = await p.member("zzy", "approver")
        approver = await p.member("zzz", "approver")
        await p.member("zzx-invited", "approver", state="invited")
        await p.member("zzx-theirs", "approver", tenant=g.other)

        async def people(**params: str) -> list[str]:
            answer = await p.ask("GET", "people", params={"q": "zz", **params})
            assert answer.status_code == 200, answer.text
            return [one["user_id"] for one in answer.json()["items"]]

        assert await people(may_approve="true") == [other, approver]
        assert await people(may_approve="false") == await people()
        assert approver not in await people()  # the first ten alone

    grid(scenario)


def test_a_mention_makes_one_notice_and_one_mail(
    grid: Run, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)

    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        ana, bruno, carla, davi = [await p.member(name, "demand-planner") for name in ("ana", "bruno", "carla", "davi")]
        await plan.edit("scale", 2, I0)
        (edit,) = (await plan.ask("GET", "/adjustments")).json()["items"]
        thread = await p.write(f"{WORDS} @[1] @[2]", ana, mentions=[bruno, ana], adjustment_id=edit["id"])
        maker = edit["created_by"]
        await g.admin.execute(
            "INSERT INTO tenancy.members (tenant_id, id, user_id, roles, state) "
            "VALUES ($1, gen_random_uuid(), $2, '{demand-planner}', 'active') ON CONFLICT DO NOTHING",
            g.acme.tenant_id,
            maker,
        )
        await p.deliver(times=3)  # the dispatcher delivers at least once
        first = {(bruno, "comment_mention", thread), (maker, "comment_reply", thread)}
        assert await p.told() == first  # and not ana, who wrote it
        answer = await p.write(f"{WORDS} @[1]", carla, mentions=[bruno], reply_to=thread)
        last = await p.write(WORDS, davi, reply_to=thread)
        await p.deliver()
        assert await p.told() == first | {
            *((bruno, "comment_mention", answer), (ana, "comment_reply", answer), (maker, "comment_reply", answer)),
            *((ana, "comment_reply", last), (carla, "comment_reply", last), (maker, "comment_reply", last)),
        }

        # One that is deleted before its turn tells nobody.
        gone = await p.write(f"{WORDS} @[1]", ana, mentions=[davi], cell=cell())
        assert (await p.ask("DELETE", f"comments/{gone}", ana)).status_code == 204
        before = await p.told()
        await p.deliver()
        assert await p.told() == before

        # The mail and the notice, which have nothing of the comment.
        mailer = Outbox()
        for notice in await delivery.due_mail(g.work, g.acme):
            await delivery.send_mail(g.work, g.acme, notice, mailer=mailer, web_url=WEB)
        mails = [mail for mail in mailer.sent if plan.id in mail.body]
        assert sorted(mail.to.split("@")[0] for mail in mails) == sorted([bruno, bruno, ana, ana, carla])
        for mail in mails:
            for private in (WORDS, "I0", "January", "scale", ana, bruno, carla, davi, "@example.test"):
                assert private not in mail.subject + mail.body, private
        assert any(f"{WEB}/plans/{plan.id}?comment={thread}" in mail.body for mail in mails)
        headers = g.api.caller(g.acme, ("viewer",)) | {"x-test-user": bruno}
        listed = (await g.api.http.get("/v1/notifications", headers=headers)).json()["items"]
        assert [(one["kind"], one["comment_id"], one["run_id"]) for one in listed] == [
            ("comment_mention", answer, None),
            ("comment_mention", thread, None),
        ]
        assert WORDS not in json.dumps(listed)

        # Nor have the event, the audit log and the answer kept for a request that is repeated.
        await p.write(WORDS, ana, key="once", cell=cell())
        for table, column in (
            ("core.outbox", "payload"),
            ("audit.events", "details"),
            ("platform.idempotency_keys", "convert_from(response_body, 'UTF8')"),
        ):
            kept = " ".join(str(row[0]) for row in await g.admin.fetch(f"SELECT {column} FROM {table}"))  # noqa: S608
            assert WORDS not in kept, table
        events = await g.admin.fetch(
            "SELECT action, details FROM audit.events WHERE target_type = 'plan_comment' AND target_id = $1", thread
        )
        assert [row["action"] for row in events] == ["plan_comment.added"]
        assert set(json.loads(events[0]["details"])) == {"scope", "version", "on", "mentions"}

    grid(scenario)
    printed = capsys.readouterr()
    logged = " ".join([*(str(record.__dict__) for record in caplog.records), printed.out, printed.err])
    assert "notification made" in logged and WORDS not in logged


def test_only_who_still_sees_the_plan_is_told(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        ana, bruno, carla, davi, maker = [
            await p.member(name, "demand-planner") for name in ("ana", "bruno", "carla", "davi", "maker")
        ]
        edit = await plan.edit("scale", 2, I0)
        async with g.admin.transaction():
            await g.admin.execute("SET LOCAL session_replication_role = replica")
            await g.admin.execute(
                "UPDATE planning.adjustments SET created_by = $1 WHERE id = $2", maker, uuid.UUID(edit["id"])
            )
        thread = await p.write(user=ana, adjustment_id=edit["id"])
        await p.write(user=bruno, reply_to=thread)
        await p.deliver()
        before = await p.told()
        # Ana's account is deleted, bruno has no role any more, and carla is disabled once she was mentioned.
        await g.admin.execute("DELETE FROM tenancy.members WHERE user_id = $1", ana)
        await g.admin.execute("UPDATE tenancy.members SET roles = '{}' WHERE user_id = $1", bruno)
        last = await p.write("@[1]", davi, mentions=[carla], reply_to=thread)
        await g.admin.execute("UPDATE tenancy.members SET state = 'disabled' WHERE user_id = $1", carla)
        # The edit is still the thread's when its first comment is deleted.
        assert (await p.ask("DELETE", f"comments/{thread}", ana)).status_code == 204
        await p.deliver()
        assert await p.told() == before | {(maker, "comment_reply", last)}

    grid(scenario)


def test_a_deleted_comment_leaves_no_text(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        ana = await p.member("ana")
        thread = await p.write(f"{WORDS} @[1]", mentions=[ana], cell=cell())
        answers = [await p.write(WORDS, reply_to=thread) for _ in range(2)]
        for gone in (thread, answers[0]):
            assert (await p.ask("DELETE", f"comments/{gone}")).status_code == 204
        (found,) = await p.read()
        assert (found["id"], found["text"], found["mentions"], found["replies"]) == (thread, None, [], 1)
        assert ids(await p.replies(thread)) == answers[1:]
        refused(await p.ask("POST", "comments", json={"text": "x", "reply_to": thread}), 404, "comment_not_found")
        kept = await g.admin.fetch(
            "SELECT body, deleted_at FROM planning.comments WHERE plan_version_id = $1 ORDER BY id", uuid.UUID(plan.id)
        )
        assert [(row["body"], row["deleted_at"] is None) for row in kept] == [
            *((None, False), (None, False), (WORDS, True)),
        ]
        query = "SELECT count(*) FROM planning.comment_mentions WHERE comment_id = $1"
        assert await g.admin.fetchval(query, uuid.UUID(thread)) == 0
        # Once nothing replies to it, nothing of it is shown.
        assert (await p.ask("DELETE", f"comments/{answers[1]}")).status_code == 204
        assert await p.read() == []

        # The database lets a comment lose its text once, and change in no other way.
        left = uuid.UUID(await p.write(cell=cell()))
        for change in ("body = 'another'", "created_by = 'x'", "deleted_at = now()", "body = NULL"):
            with pytest.raises(asyncpg.CheckViolationError):
                await g.admin.execute(f"UPDATE planning.comments SET {change} WHERE id = $1", left)  # noqa: S608
        with pytest.raises(asyncpg.CheckViolationError):
            await g.admin.execute(
                "UPDATE planning.comments SET body = 'back', deleted_at = NULL WHERE id = $1", uuid.UUID(thread)
            )

    grid(scenario)


def test_comments_have_a_bound(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        monkeypatch.setattr(service, "MAX_COMMENTS", 4)
        monkeypatch.setattr(service, "MAX_REPLIES", 2)
        thread = await p.write(key="again")
        assert await p.write(key="again") == thread and len(await p.read()) == 1  # a repeated request is one comment
        gone = await p.write(reply_to=thread)
        await p.write(reply_to=thread)
        assert (await p.ask("DELETE", f"comments/{gone}")).status_code == 204  # and still counts
        body = {"text": "x", "reply_to": thread}
        refused(await p.ask("POST", "comments", json=body), 409, "too_many_comments")
        await p.write()
        refused(await p.ask("POST", "comments", json={"text": "x", "cell": cell()}), 409, "too_many_comments")

    grid(scenario)


def test_a_new_version_starts_without_comments_and_a_plan_takes_its_own_with_it(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        p = People(plan)
        edit = await plan.edit("scale", 2, I0)
        ana = await p.member("ana")
        thread = await p.write("@[1]", mentions=[ana], adjustment_id=edit["id"])
        await p.write(reply_to=thread)
        copy = await copied(plan)
        assert await People(copy).read() == []
        (carried,) = (await copy.ask("GET", "/adjustments")).json()["items"]
        assert carried["carried_from"] == edit["seq"]  # where to find those on the edit
        async with g.admin.transaction():
            of = uuid.UUID(copy.id), uuid.UUID(plan.id)
            await g.admin.execute("ALTER TABLE planning.plan_versions DISABLE TRIGGER USER")
            await g.admin.execute("UPDATE planning.plan_versions SET based_on = NULL WHERE id = $1", of[0])
            await g.admin.execute("ALTER TABLE planning.plan_versions ENABLE TRIGGER USER")
            for table in ("adjustments", "adjustment_folds", "plan_version_hierarchies", "grid_load_failures"):
                await g.admin.execute(f"DELETE FROM planning.{table} WHERE plan_version_id = $1", of[1])  # noqa: S608
            await g.admin.execute("DELETE FROM planning.plan_versions WHERE id = $1", of[1])
        for table, column in (("comments", "plan_version_id"), ("comment_mentions", "comment_id")):
            query = f"SELECT count(*) FROM planning.{table} WHERE {column} = ANY($1)"  # noqa: S608
            assert await g.admin.fetchval(query, [of[1], uuid.UUID(thread)]) == 0

    grid(scenario)


def test_the_worker_reads_no_text(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        worker = await connect_as(WORKER, await g.admin.fetchval("SELECT current_database()"))
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await worker.fetch("SELECT body FROM planning.comments")
        finally:
            await worker.close()

    grid(scenario)


def test_a_downgrade_leaves_the_notices_of_runs(migrated: str) -> None:
    """The version before knows neither kind, nor a notice without a run."""

    async def write() -> None:
        admin = await connect_as(ADMIN, migrated)
        try:
            for n in range(2):  # tenants
                tenant = await admin.fetchval(
                    "INSERT INTO tenancy.tenants (id, slug, name) VALUES (gen_random_uuid(), $1, $1) RETURNING id",
                    f"tenant-{n}",
                )
                for kind, about in (("run_completed", "run_id"), ("comment_mention", "plan_version_id, comment_id")):
                    ids_ = ", ".join("gen_random_uuid()" for _ in about.split(","))
                    await admin.execute(
                        f"INSERT INTO notifications.notices (tenant_id, id, user_id, kind, {about}, scope, in_app) "  # noqa: S608
                        f"VALUES ($1, gen_random_uuid(), 'ana', $2, {ids_}, 'default', true)",
                        tenant,
                        kind,
                    )
                    await admin.execute(
                        "INSERT INTO notifications.preferences (tenant_id, user_id, kind, in_app, mail, updated_at) "
                        "VALUES ($1, 'ana', $2, true, false, now())",
                        tenant,
                        kind,
                    )
        finally:
            await admin.close()

    async def left() -> list[list[str]]:
        admin = await connect_as(ADMIN, migrated)
        try:
            return [
                [row["kind"] for row in await admin.fetch(f"SELECT kind FROM notifications.{table}")]  # noqa: S608
                for table in ("notices", "preferences")
            ]
        finally:
            await admin.close()

    asyncio.run(write())
    command.downgrade(alembic_config(), "2f8c6a1e9b35")
    assert asyncio.run(left()) == [["run_completed"] * 2] * 2
    command.upgrade(alembic_config(), "head")
