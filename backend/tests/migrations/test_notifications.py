"""Notifications (issue #115) on a migrated throwaway database: an event of the outbox tells its user once, where they
want it; the mail is retried and its log kept; the API shows a user their own.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from temporalio.worker import Worker
from test_ingestion import grants, new_tenant, runtime
from test_me import signed_in
from test_user_locale import with_api

from horizon.core.db_roles import ADMIN, API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.outbox import write_event
from horizon.core.permissions import SUPPLY_PLANNER
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.outbox_dispatch import deliver_event
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.modules.notifications import api as notifications
from horizon.modules.notifications.application import delivery, notices
from horizon.modules.notifications.application.delivery import Outcome
from horizon.modules.notifications.domain.notices import (
    ALWAYS_TOLD,
    MAX_ATTEMPTS,
    MISSED_TOPIC,
    RETENTION,
    URGENT_TOPIC,
    About,
    Channels,
    NoticeKind,
)
from horizon.modules.notifications.infrastructure import tables
from horizon.modules.notifications.infrastructure.mailer import Mail, MailDeferred, MailRefused, MailServerDown
from horizon.modules.notifications.workflows import starter

pytestmark = pytest.mark.integration

COMPLETED, FAILED = "forecasting.run_completed", "forecasting.run_failed"
WEB = "https://app.example.test"
PAGE = PageParams(10, None)


@dataclass
class Outbox:
    """A mailer that keeps what it is given. `fails` are raised first, one per mail."""

    fails: list[Exception] = field(default_factory=list)
    sent: list[Mail] = field(default_factory=list)
    tried: list[Mail] = field(default_factory=list)

    def send(self, mail: Mail) -> None:
        self.tried.append(mail)
        if self.fails:
            raise self.fails.pop(0)
        self.sent.append(mail)


@dataclass
class World:
    api: UnitOfWork
    work: UnitOfWork
    owner: UnitOfWork
    acme: TenantContext
    globex: TenantContext
    mailer: Outbox = field(default_factory=Outbox)

    async def member(self, user: str, *, locale: str | None = "pt-BR", state: str = "active", **row: Any) -> None:  # noqa: ANN401
        """A member of acme, as the identity worker would write them."""
        async with self.owner.engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO tenancy.members (tenant_id, id, user_id, email, locale, roles, state) "
                    "VALUES (:tenant, :id, :user, :email, :locale, :roles, :state)"
                ),
                {
                    "tenant": self.acme.tenant_id,
                    "id": uuid.uuid4(),
                    "user": user,
                    "email": row.get("email", f"{user}@example.test"),
                    "locale": locale,
                    "roles": row.get("roles", ["viewer"]),
                    "state": state,
                },
            )

    async def happen(self, user: str | None, topic: str = COMPLETED, *, times: int = 1) -> uuid.UUID:
        """A run or a purchase calculation of `user` ends: its event, delivered `times` times. Returns the id."""
        run_id, event_id = uuid.uuid4(), uuid.uuid4()
        consumers = notifications.consumers(self.work)
        async with self.work.transaction(self.acme) as connection:
            named = "calculation_id" if topic == URGENT_TOPIC else "run_id"
            payload = {"scope": "default", "requested_by": user}
            if topic != MISSED_TOPIC:  # which has no run
                payload[named] = str(run_id)
            await write_event(connection, self.acme, event_id, topic, payload)
        for _ in range(times):
            assert await deliver_event(self.work, self.acme, event_id, consumers)
            await self.change("UPDATE core.outbox SET dispatched_at = NULL WHERE event_id = :id", id=event_id)
        return run_id

    async def miss(self, user: str | None, *, times: int = 1) -> None:
        """A scheduled start of `user` is given up: its event, delivered `times` times."""
        await self.happen(user, MISSED_TOPIC, times=times)

    async def send(self) -> list[Outcome]:
        """One attempt at every mail of acme that is due."""
        return [
            await delivery.send_mail(self.work, self.acme, one, mailer=self.mailer, web_url=WEB)
            for one in await delivery.due_mail(self.work, self.acme)
        ]

    async def change(self, statement: str, **values: Any) -> None:  # noqa: ANN401
        async with self.owner.engine.begin() as connection:
            await connection.execute(text(statement), values)

    async def make_due(self) -> None:
        await self.change("UPDATE notifications.deliveries SET next_attempt_at = now() WHERE status = 'pending'")

    async def log(self) -> list[tuple[str, int, str | None]]:
        async with self.api.transaction(self.acme) as connection:
            found = await connection.execute(
                text("SELECT status, attempts, error_code FROM notifications.deliveries ORDER BY notice_id")
            )
            return [(row[0], row[1], row[2]) for row in found]

    async def listed(self, user: str, tenant: TenantContext | None = None) -> list[tuple[str, uuid.UUID]]:
        found, _ = await notices.list_notices(self.api, tenant or self.acme, user, PAGE, unread=False)
        return [
            (one.kind.value, one.about.run_id or one.about.comment_id or one.about.calculation_id or uuid.uuid4())
            for one in found
        ]


def in_world(tenants: list[TenantContext], scenario: Callable[[World], Awaitable[None]]) -> None:
    async def main() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        async with runtime(API) as (api, _), runtime(WORKER) as (work, _), runtime(ADMIN) as (owner, _):
            await scenario(World(api, work, owner, acme, globex))

    asyncio.run(main())


# What a notice of each kind is of, and its scope.
OF_KIND: dict[NoticeKind, tuple[About, str]] = {
    NoticeKind.RUN_COMPLETED: (About(run_id=uuid.uuid4()), "default"),
    NoticeKind.RUN_FAILED: (About(run_id=uuid.uuid4()), "default"),
    NoticeKind.COMMENT_MENTION: (About(plan_version_id=uuid.uuid4(), comment_id=uuid.uuid4()), "default"),
    NoticeKind.COMMENT_REPLY: (About(plan_version_id=uuid.uuid4(), comment_id=uuid.uuid4()), "default"),
    NoticeKind.SSO_ENDING: (About(), "2027-03-01"),
    NoticeKind.SCIM_KEY_ENDING: (About(), "2027-03-01"),
    NoticeKind.SUPPORT_REQUESTED: (About(support=True), "support"),
    NoticeKind.SUPPORT_OPENED: (About(support=True), "support"),
    NoticeKind.DEADLINE_SOON: (About(sop_cycle_id=uuid.uuid4(), sop_stage="demand_review"), "default"),
    NoticeKind.DEADLINE_PASSED: (About(plan_version_id=uuid.uuid4()), "default"),
    NoticeKind.SCHEDULE_MISSED: (About(schedule=True), "default"),
    NoticeKind.URGENT_PURCHASES: (About(calculation_id=uuid.uuid4()), "purchases"),
}


def test_the_tables_take_every_kind_of_notice(migrated: str, tenants: list[TenantContext]) -> None:
    """Each migration that adds a kind writes the checks again: one that forgets a kind of another fails here."""

    async def scenario(w: World) -> None:
        assert set(OF_KIND) == set(NoticeKind)
        async with w.work.transaction(w.acme) as connection:
            for kind, (about, scope) in OF_KIND.items():
                await tables.add_notice(
                    connection, w.acme.tenant_id, uuid7(), "ana", kind, about, scope, Channels(mail=False)
                )
        every = PageParams(limit=len(NoticeKind), cursor=None)
        found, _ = await notices.list_notices(w.api, w.acme, "ana", every, unread=False)
        assert {one.kind for one in found} == set(NoticeKind)
        chosen = {kind: Channels(mail=False) for kind in NoticeKind if kind not in ALWAYS_TOLD}
        assert await notices.set_channels(w.api, w.acme, "ana", chosen) == chosen

    in_world(tenants, scenario)


# ---- who is told, once ------------------------------------------------------------------------------------ #


def test_a_run_that_ended_tells_the_user_who_started_it_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.member("ana")
        done = await w.happen("ana", times=3)  # the dispatcher delivers at least once
        failed = await w.happen("ana", FAILED)

        assert await w.listed("ana") == [("run_failed", failed), ("run_completed", done)]  # the newest first
        assert await w.listed("bruno") == []
        assert await w.listed("ana", w.globex) == []
        assert await w.send() == [Outcome.SENT, Outcome.SENT]
        assert await w.send() == []  # a finished delivery is not sent again
        assert sorted(mail.subject for mail in w.mailer.sent) == ["Sua previsão falhou", "Sua previsão terminou"]
        assert {mail.to for mail in w.mailer.sent} == {"ana@example.test"}
        assert f"{WEB}/forecast-runs/{done}" in "".join(mail.body for mail in w.mailer.sent)
        assert await w.log() == [("sent", 1, None), ("sent", 1, None)]

    in_world(tenants, scenario)


def test_a_run_without_a_user_tells_nobody(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.happen(None)  # an API key's
        assert await w.log() == []

    in_world(tenants, scenario)


def test_who_saved_a_schedule_is_told_once_that_its_forecast_did_not_start(
    migrated: str, tenants: list[TenantContext]
) -> None:
    """Where they want that kind; of no run, and with no name."""

    async def scenario(w: World) -> None:
        for user in ("ana", "bruno", "caio", "davi"):
            await w.member(user)
        for user, channels in (
            ("bruno", Channels(mail=False)),
            ("caio", Channels(in_app=False)),
            ("davi", Channels(in_app=False, mail=False)),
        ):
            await notices.set_channels(w.api, w.acme, user, {NoticeKind.SCHEDULE_MISSED: channels})
        await w.miss("ana", times=3)  # the dispatcher delivers at least once
        [notice] = (await notices.list_notices(w.api, w.acme, "ana", PAGE, unread=True))[0]
        assert (notice.kind, notice.about, notice.scope) == (
            NoticeKind.SCHEDULE_MISSED,
            About(schedule=True),
            "default",
        )
        for user in ("bruno", "caio", "davi", None):  # None: an API key saved it
            await w.miss(user)
        assert [len(await w.listed(user)) for user in ("ana", "bruno", "caio", "davi")] == [1, 1, 0, 0]
        assert await w.listed("ana", w.globex) == []

        assert await w.send() == [Outcome.SENT] * 2
        assert sorted(mail.to for mail in w.mailer.sent) == ["ana@example.test", "caio@example.test"]
        mail = w.mailer.sent[0]
        assert mail.subject == "Sua previsão agendada não começou"
        assert '"default"' in mail.body and f"{WEB}/forecast-runs\n" in mail.body

    in_world(tenants, scenario)


def test_nobody_is_mailed_of_the_schedule_of_somebody_who_left(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.member("ana", roles=["tenant-admin"])
        await w.member("bruno", state="disabled")
        for user in ("bruno", "removed"):
            await w.miss(user)
        assert await w.send() == [Outcome.SKIPPED] * 2
        assert w.mailer.tried == []
        assert await w.listed("ana") == []

    in_world(tenants, scenario)


def test_supply_planners_are_told_of_urgent_purchases_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.member("ana", roles=["viewer", SUPPLY_PLANNER])
        await w.member("bruno", roles=[SUPPLY_PLANNER])
        nobody = {NoticeKind.URGENT_PURCHASES: Channels(in_app=True, mail=False)}
        await notices.set_channels(w.api, w.acme, "bruno", nobody)
        made = await w.happen("system:replenishment-start", URGENT_TOPIC, times=3)
        for user in ("ana", "bruno"):
            assert await w.listed(user) == [("urgent_purchases", made)]
        assert await w.send() == [Outcome.SENT]
        (mail,) = w.mailer.sent
        assert (mail.to, mail.subject) == ("ana@example.test", "Novas sugestões urgentes de compra")
        assert f"{WEB}/purchases" in mail.body

        await w.happen("ana", URGENT_TOPIC)  # she asked for this one, and is looking at it
        assert [len(await w.listed(user)) for user in ("ana", "bruno")] == [1, 2]

    in_world(tenants, scenario)


def test_nobody_else_is_told_of_purchases(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.member("ana", roles=["viewer", "demand-planner", "approver"])
        await w.member("bruno", roles=[SUPPLY_PLANNER], state="disabled")
        await w.member("caio", roles=[SUPPLY_PLANNER])
        await w.happen("system:replenishment-start", URGENT_TOPIC)
        assert [len(await w.listed(user)) for user in ("ana", "bruno", "caio")] == [0, 0, 1]
        assert await w.listed("caio", w.globex) == []

    in_world(tenants, scenario)


# ---- preferences ------------------------------------------------------------------------------------------ #


def test_each_kind_and_channel_is_turned_off_on_its_own(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        for user in ("ana", "bruno"):
            await w.member(user)
        everywhere = dict.fromkeys((kind for kind in NoticeKind if kind not in ALWAYS_TOLD), Channels())
        chosen = {NoticeKind.RUN_COMPLETED: Channels(in_app=False), NoticeKind.RUN_FAILED: Channels(mail=False)}
        assert await notices.set_channels(w.api, w.acme, "ana", chosen) == {
            **everywhere,
            **chosen,
        }
        assert await notices.get_channels(w.api, w.acme, "bruno") == everywhere
        assert await notices.get_channels(w.api, w.globex, "ana") == everywhere

        await w.happen("ana")
        failed = await w.happen("ana", FAILED)
        assert await w.listed("ana") == [("run_failed", failed)]
        assert await notices.count_unread(w.api, w.acme, "ana") == 1
        await w.send()
        assert [mail.subject for mail in w.mailer.sent] == ["Sua previsão terminou"]

        nothing = {NoticeKind.RUN_COMPLETED: Channels(in_app=False, mail=False)}
        saved = await notices.set_channels(w.api, w.acme, "ana", nothing)
        assert saved == {
            **everywhere,
            **chosen,
            **nothing,
        }  # the kind left out stays as it was
        await w.happen("ana")
        assert len(await w.log()) == 1  # no notice and no mail

        await w.happen("bruno")  # who chose nothing
        assert [kind for kind, _ in await w.listed("bruno")] == ["run_completed"]
        assert await w.send() == [Outcome.SENT]

    in_world(tenants, scenario)


# ---- the language and the address ------------------------------------------------------------------------- #


def test_the_mail_is_in_the_language_of_the_user(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        for user, invited, chosen in (("ana", "en", None), ("bruno", "pt-BR", "en"), ("caio", "en", "pt-BR")):
            await w.member(user, locale=invited)
            if chosen is not None:
                await w.change(
                    "INSERT INTO identity.user_preferences (tenant_id, user_id, locale) VALUES (:t, :u, :l)",
                    t=w.acme.tenant_id,
                    u=user,
                    l=chosen,
                )
            await w.happen(user)
        await w.send()
        assert {mail.to.split("@")[0]: mail.language for mail in w.mailer.sent} == {
            "ana": "en",
            "bruno": "en",
            "caio": "pt-BR",
        }

    in_world(tenants, scenario)


def test_nobody_without_a_working_address_is_written_to(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.member("disabled", state="disabled")
        await w.member("unknown", email=None)
        await w.member("odd", email="odd@example.test\r\nbcc: eve@example.test")
        for user in ("disabled", "unknown", "odd", "federated"):  # a federated user is no member here
            await w.happen(user)
        assert await w.send() == [Outcome.SKIPPED] * 4
        assert await w.log() == [("skipped", 0, "no_address")] * 4
        assert w.mailer.tried == []
        assert len(await w.listed("federated")) == 1  # told in the app

    in_world(tenants, scenario)


# ---- retries and the log ---------------------------------------------------------------------------------- #


def test_a_deferred_mail_goes_later_with_the_same_id(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.member("ana")
        w.mailer.fails = [MailDeferred("smtp_450"), MailServerDown("unreachable")]
        await w.happen("ana")
        assert await w.send() == [Outcome.DEFERRED]
        assert await w.log() == [("pending", 1, "smtp_450")]
        assert await w.send() == []  # not before its wait is over
        await w.make_due()
        assert await w.send() == [Outcome.SERVER_DOWN]
        await w.make_due()
        assert await w.send() == [Outcome.SENT]
        assert await w.log() == [("sent", 3, None)]
        assert len({mail.message_id for mail in w.mailer.tried}) == 1

    in_world(tenants, scenario)


def test_a_refused_mail_and_the_last_attempt_end_the_delivery(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.member("ana")
        w.mailer.fails = [MailRefused("smtp_550")]
        await w.happen("ana")
        assert await w.send() == [Outcome.FAILED]
        assert await w.log() == [("failed", 1, "smtp_550")]

        w.mailer.fails = [MailDeferred("smtp_450")] * MAX_ATTEMPTS
        await w.happen("ana")
        for _ in range(MAX_ATTEMPTS):
            await w.make_due()
            [outcome] = await w.send()
        assert outcome is Outcome.FAILED
        await w.make_due()
        assert await w.send() == []
        assert (await w.log())[1] == ("failed", MAX_ATTEMPTS, "smtp_450")

    in_world(tenants, scenario)


def test_a_worker_that_dies_while_it_sends_leaves_the_mail_for_later_and_not_for_ever(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(w: World) -> None:
        await w.member("ana")
        w.mailer.fails = [RuntimeError("the process died")] * MAX_ATTEMPTS
        await w.happen("ana")
        for attempt in range(1, MAX_ATTEMPTS + 1):
            with pytest.raises(RuntimeError):
                await w.send()
            assert await w.log() == [("pending", attempt, None)]  # counted before it was sent
            assert await w.send() == []  # a retried activity does not send it again at once
            await w.make_due()
        assert await w.send() == [Outcome.FAILED]
        assert await w.log() == [("failed", MAX_ATTEMPTS, "interrupted")]
        assert len(w.mailer.tried) == MAX_ATTEMPTS

    in_world(tenants, scenario)


def test_old_news_is_not_mailed_after_a_long_outage(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.member("ana")
        await w.happen("ana")
        await w.change("UPDATE notifications.notices SET created_at = now() - interval '49 hours'")
        assert await w.send() == [Outcome.FAILED]
        assert await w.log() == [("failed", 0, "expired")]
        assert w.mailer.tried == []
        assert len(await w.listed("ana")) == 1  # the app still has it

    in_world(tenants, scenario)


def test_two_senders_send_one_mail(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.member("ana")
        await w.happen("ana")
        [notice_id] = await delivery.due_mail(w.work, w.acme)
        both = [delivery.send_mail(w.work, w.acme, notice_id, mailer=w.mailer, web_url=WEB) for _ in "12"]
        assert sorted(await asyncio.gather(*both)) == [Outcome.NOT_DUE, Outcome.SENT]
        assert len(w.mailer.sent) == 1

    in_world(tenants, scenario)


# ---- the schedule and the workflow ------------------------------------------------------------------------ #


def test_the_scheduler_sends_what_is_due_stops_at_an_outage_and_removes_the_old(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = f"test-mail-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(starter, "NOTIFICATIONS_TASK_QUEUE", queue)

    async def scenario(w: World) -> None:
        client = await connect(load_settings())
        runs = StartedRuns.in_postgres(w.api)
        looked: list[datetime | None] = []

        async def look(context: TenantContext, item: str, _due: datetime, now: datetime) -> datetime | None:
            looked.append(await notifications.start_due_mail(client, grants(), runs, w.api, context, item, now))
            return looked[-1]

        async def tick() -> None:
            """The scheduler's next look at acme, and the workflow it starts, if any, to its end."""
            await asyncio.sleep(1.05)  # a grant drives one run, and is named by its second
            await w.change("UPDATE core.due_work SET due_at = now() WHERE kind = 'notification-mail'")
            assert (await run_due(w.api.engine, {notifications.MAIL_KIND: look})).failed == 0
            handle = client.get_workflow_handle(workflow_id(str(w.acme.tenant_id), notifications.MAIL_KIND, "mail"))
            await handle.result()

        for _ in range(3):
            await w.happen("ana")
        await w.member("ana")
        async with Worker(
            client,
            task_queue=queue,
            workflows=list(notifications.WORKFLOWS),
            activities=list(notifications.mail_activities(w.work, w.mailer, WEB)),
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(w.work))],
        ):
            w.mailer.fails = [MailServerDown("unreachable")]
            await tick()
            assert [row[:2] for row in await w.log()].count(("pending", 0)) == 2  # the others keep their attempts
            await tick()
            assert (len(w.mailer.sent), len(w.mailer.tried)) == (2, 3)
            await w.make_due()
            await tick()
            assert [status for status, *_ in await w.log()] == ["sent"] * 3
            await tick()  # nothing is due: no workflow, and the next look is when the oldest notice gets old
            last = looked[-1]
            assert last is not None and last > datetime.now(UTC) + RETENTION - timedelta(minutes=5)

            await w.change(
                "UPDATE notifications.notices SET created_at = now() - interval '91 days' "
                "WHERE id <> (SELECT max(id::text)::uuid FROM notifications.notices)"
            )
            await tick()
            assert (len(await w.listed("ana")), len(await w.log())) == (1, 1)

    in_world(tenants, scenario)


# ---- the API ---------------------------------------------------------------------------------------------- #


def test_a_user_reads_marks_and_chooses_only_their_own(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(http: httpx.AsyncClient) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        async with runtime(API) as (api, _), runtime(WORKER) as (work, _), runtime(ADMIN) as (owner, _):
            w = World(api, work, owner, acme, globex)
            made = [await w.happen("user-ana") for _ in range(3)]
        ana, bruno = signed_in(acme, "user-ana", "Ana"), signed_in(acme, "user-bruno", "Bruno")  # no role is needed
        elsewhere = signed_in(globex, "user-ana", "Ana")

        async def unread(caller: dict[str, str]) -> int:
            return int((await http.get("/v1/notifications/unread-count", headers=caller)).json()["unread"])

        first = (await http.get("/v1/notifications", params={"limit": 2}, headers=ana)).json()
        rest = (await http.get("/v1/notifications", params={"cursor": first["next_cursor"]}, headers=ana)).json()
        items = [*first["items"], *rest["items"]]
        assert [one["run_id"] for one in items] == [str(run_id) for run_id in reversed(made)]
        assert (items[0]["kind"], items[0]["scope"], items[0]["read_at"]) == ("run_completed", "default", None)
        assert [await unread(caller) for caller in (ana, bruno, elsewhere)] == [3, 0, 0]

        path = f"/v1/notifications/{items[0]['id']}:read"
        for stranger in (bruno, elsewhere):
            refused = await http.post(path, headers=stranger)
            assert (refused.status_code, refused.json()["code"]) == (404, "notification_not_found")
        assert [(await http.post(path, headers=ana)).status_code for _ in "12"] == [204, 204]
        left = (await http.get("/v1/notifications", params={"unread": True}, headers=ana)).json()["items"]
        assert [one["id"] for one in left] == [one["id"] for one in items[1:]]
        assert (await http.post("/v1/notifications:read-all", headers=bruno)).status_code == 204
        assert await unread(ana) == 2
        assert (await http.post("/v1/notifications:read-all", headers=ana)).status_code == 204
        assert await unread(ana) == 0

        preferences = "/v1/me/notification-preferences"
        body = {"preferences": [{"kind": "run_completed", "in_app": True, "mail": False}]}
        saved = await http.put(preferences, json=body, headers=ana)
        assert saved.status_code == 200, saved.text
        assert (await http.get(preferences, headers=ana)).json() == saved.json()
        assert saved.json()["preferences"][0] == body["preferences"][0]
        assert (await http.get(preferences, headers=bruno)).json()["preferences"][0]["mail"] is True

    with_api(scenario)
