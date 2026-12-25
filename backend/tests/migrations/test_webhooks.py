"""Webhooks (issue #133) on a migrated throwaway database: an event reaches the endpoints that want it, signed; attempts
are retried and logged; an endpoint that keeps failing is switched off; the secret is shown once. No request leaves the
process: `Receiver` stands in for the sender, which has tests of its own.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from cryptography.exceptions import InvalidTag
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from temporalio.worker import Worker
from test_ingestion import grants, new_tenant, runtime
from test_me import signed_in
from test_plan_versions import VERSIONS, Plans, with_plans
from test_user_locale import with_api

from horizon.core.db_roles import ADMIN, API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.outbox import write_event
from horizon.core.permissions import APPROVER, PLANNING_ADMIN, TENANT_ADMIN
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect, tenant_keys
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.codec import TenantKeys
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.outbox_dispatch import deliver_event
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.modules.audit.api import Actor
from horizon.modules.forecasting import api as forecasting
from horizon.modules.planning import api as planning
from horizon.modules.webhooks import api as webhooks
from horizon.modules.webhooks.application import delivery, endpoints
from horizon.modules.webhooks.application.delivery import Outcome
from horizon.modules.webhooks.domain.errors import WebhookLimitReached, WebhookNotFound
from horizon.modules.webhooks.domain.webhooks import MAX_ATTEMPTS, MAX_ENDPOINTS, RETENTION, SOURCES, EventType
from horizon.modules.webhooks.infrastructure.secret_box import SealedSecret, SecretBox
from horizon.modules.webhooks.infrastructure.sender import Refused, SendError, Unanswered
from horizon.modules.webhooks.workflows import starter

pytestmark = pytest.mark.integration

COMPLETED, FAILED = "forecasting.run_completed", "forecasting.run_failed"
URL = "https://hooks.example.com/in"
PAGE = PageParams(50, None)
ADMINISTRATOR, SYSTEM = Actor.user("user-ana"), Actor.system("a-workflow")

type Request = tuple[str, Mapping[str, str], bytes]


@dataclass
class Receiver:
    """Keeps every request. `fails` are raised first, one per request; `silent` URLs never answer."""

    fails: list[Exception] = field(default_factory=list)
    silent: set[str] = field(default_factory=set)
    requests: list[Request] = field(default_factory=list)

    async def send(self, url: str, headers: Mapping[str, str], body: bytes) -> int:
        self.requests.append((url, headers, body))
        if url in self.silent:
            raise Unanswered("timeout")
        if self.fails:
            raise self.fails.pop(0)
        return 204


def signed_by(secret: str, request: Request) -> bool:
    """Whether a receiver with this secret accepts the request's signature."""
    _, headers, body = request
    sent_at, *macs = headers["Horizon-Signature"].split(",")
    expected = hmac.new(secret.encode(), sent_at.removeprefix("t=").encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"v1={expected}" in macs


@dataclass
class World:
    api: UnitOfWork
    work: UnitOfWork
    owner: UnitOfWork
    acme: TenantContext
    globex: TenantContext
    keys: TenantKeys
    receiver: Receiver = field(default_factory=Receiver)
    now: float = 1_798_200_000.0

    @property
    def box(self) -> SecretBox:
        return SecretBox(self.keys)

    async def endpoint(
        self,
        url: str = URL,
        events: Sequence[EventType] = tuple(EventType),
        tenant: TenantContext | None = None,
    ) -> endpoints.NewEndpoint:
        return await endpoints.create_endpoint(
            self.api, self.box, tenant or self.acme, url=url, events=events, actor=ADMINISTRATOR
        )

    async def happen(self, topic: str = COMPLETED, *, times: int = 1, tenant: TenantContext | None = None) -> uuid.UUID:
        """An event of the tenant (acme), delivered `times` times. Returns its id."""
        event_id, context = uuid.uuid4(), tenant or self.acme
        payload = {"run_id": str(uuid.uuid4()), "scope": "default", "requested_by": "user-ana", "as_of": "2026-12-01"}
        async with self.work.transaction(context) as connection:
            await write_event(connection, context, event_id, topic, payload)
        for _ in range(times):
            assert await deliver_event(self.work, context, event_id, webhooks.consumers(self.work))
            await self.change("UPDATE core.outbox SET dispatched_at = NULL WHERE event_id = :id", id=event_id)
        return event_id

    async def send(self) -> list[Outcome]:
        """One attempt at every delivery of acme that is due."""
        return [await self.attempt(one) for one, _ in await delivery.due(self.work, self.acme)]

    async def attempt(self, delivery_id: uuid.UUID, tenant: TenantContext | None = None) -> Outcome:
        return await delivery.attempt(
            self.work,
            self.box,
            self.receiver,
            tenant or self.acme,
            delivery_id,
            actor=SYSTEM,
            clock=lambda: self.now,
        )

    async def change(self, statement: str, **values: Any) -> None:  # noqa: ANN401
        async with self.owner.engine.begin() as connection:
            await connection.execute(text(statement), values)

    async def make_due(self) -> None:
        await self.change("UPDATE webhooks.deliveries SET next_attempt_at = now() WHERE status = 'pending'")

    async def log(self) -> list[tuple[str, int, int | None, str | None]]:
        """The log as the API shows it, the oldest first."""
        found, _ = await endpoints.list_deliveries(self.api, self.acme, PAGE, endpoint_id=None)
        return [(one.status.value, one.attempts, one.response_status, one.error_code) for one in reversed(found)]

    async def audited(self) -> list[tuple[str, str]]:
        async with self.api.transaction(self.acme) as connection:
            found = await connection.execute(
                text("SELECT action, actor_type FROM audit.events WHERE action LIKE 'webhook.%' ORDER BY occurred_at")
            )
            return [(row[0], row[1]) for row in found]


def in_world(tenants: list[TenantContext], scenario: Callable[[World], Awaitable[None]]) -> None:
    async def main() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        keys = tenant_keys(load_settings())
        assert keys is not None
        async with runtime(API) as (api, _), runtime(WORKER) as (work, _), runtime(ADMIN) as (owner, _):
            await scenario(World(api, work, owner, acme, globex, keys))

    asyncio.run(main())


# ---- who gets an event ------------------------------------------------------------------------------------ #


def test_an_event_reaches_the_endpoints_that_want_it_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        early = await w.happen()  # before there was an endpoint
        everything = await w.endpoint()
        await w.endpoint("https://failures.example.com/", [EventType.RUN_FAILED])
        await w.endpoint("https://globex.example.com/", tenant=w.globex)
        assert await deliver_event(w.work, w.acme, early, webhooks.consumers(w.work))
        assert await w.log() == []

        done, failed = await w.happen(times=3), await w.happen(FAILED)  # the dispatcher delivers at least once
        assert await w.send() == [Outcome.DELIVERED] * 3
        assert await w.send() == []  # a finished delivery is not sent again
        got = sorted((url, json.loads(body)["type"], json.loads(body)["id"]) for url, _, body in w.receiver.requests)
        assert got == [
            ("https://failures.example.com/", "forecast_run.failed", str(failed)),
            (URL, "forecast_run.completed", str(done)),
            (URL, "forecast_run.failed", str(failed)),
        ]
        [completed] = [one for one in w.receiver.requests if b"completed" in one[2]]
        assert signed_by(everything.secret, completed)
        assert set(json.loads(completed[2])["data"]) == {"run_id", "scope"}  # not who asked, nor any value
        assert await w.log() == [("delivered", 1, 204, None)] * 3

    in_world(tenants, scenario)


def test_the_events_come_from_the_topics_the_modules_write() -> None:
    assert set(SOURCES) == {forecasting.COMPLETED_TOPIC, forecasting.FAILED_TOPIC, planning.PUBLISHED_TOPIC}
    assert {source.type for source in SOURCES.values()} == set(EventType)


@pytest.mark.usefixtures("local_lake")
def test_publishing_a_plan_tells_its_subscribers(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        receiver, keys = Receiver(), tenant_keys(load_settings())
        assert keys is not None
        body = {"url": URL, "events": ["plan_version.published"]}
        made = await p.ask("POST", "/v1/webhooks", TENANT_ADMIN, json=body)
        assert made.status_code == 201, made.text
        run_id = await p.run()
        path = await p.made(run_id, "in_review")

        async def told() -> list[uuid.UUID]:
            async with p.work.transaction(p.acme) as connection:
                query = text("SELECT event_id FROM core.outbox WHERE topic = :topic")
                return list((await connection.execute(query, {"topic": planning.PUBLISHED_TOPIC})).scalars())

        assert await told() == []
        assert (await p.move(path, "publish", APPROVER)).status_code == 200
        [event_id] = await told()
        assert await deliver_event(p.work, p.acme, event_id, webhooks.consumers(p.work))
        [(delivery_id, _)] = await delivery.due(p.work, p.acme)
        outcome = await delivery.attempt(p.work, SecretBox(keys), receiver, p.acme, delivery_id, actor=SYSTEM)

        assert outcome is Outcome.DELIVERED
        assert signed_by(made.json()["secret"], receiver.requests[0])
        sent = json.loads(receiver.requests[0][2])
        version_id = path.removeprefix(f"{VERSIONS}/")
        assert (sent["id"], sent["type"]) == (str(event_id), "plan_version.published")
        assert sent["data"] == {"plan_version_id": version_id, "version": 1, "run_id": run_id, "scope": "default"}

    with_plans(tenants, scenario)


def test_the_api_writes_events_but_cannot_mark_them_delivered(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        event_id = uuid.uuid4()
        async with w.api.transaction(w.acme) as connection:
            assert await write_event(connection, w.acme, event_id, planning.PUBLISHED_TOPIC, {})
            assert not await write_event(connection, w.acme, event_id, planning.PUBLISHED_TOPIC, {})
        for refused in ("UPDATE core.outbox SET dispatched_at = now()", "SELECT payload FROM core.outbox"):
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with w.api.transaction(w.acme) as connection:
                    await connection.execute(text(refused))

    in_world(tenants, scenario)


# ---- the secret ------------------------------------------------------------------------------------------- #


def test_the_secret_is_shown_once_and_stored_encrypted(
    migrated: str, connect: Callable[[str, str], Awaitable[asyncpg.Connection]], tenants: list[TenantContext]
) -> None:
    async def scenario(http: httpx.AsyncClient) -> None:
        acme = await new_tenant(tenants, "acme")
        ana = signed_in(acme, "user-ana", "Ana", TENANT_ADMIN)
        made = await http.post("/v1/webhooks", json={"url": URL, "events": ["forecast_run.failed"]}, headers=ana)
        assert (made.status_code, made.headers["cache-control"]) == (201, "no-store")
        secret, path = made.json()["secret"], f"/v1/webhooks/{made.json()['id']}"
        rotated = await http.post(f"{path}:rotate-secret", headers=ana)
        assert (rotated.status_code, rotated.headers["cache-control"]) == (200, "no-store")
        assert rotated.json()["secret"] != secret

        for shown in (await http.get(path, headers=ana), await http.get("/v1/webhooks", headers=ana)):
            assert shown.status_code == 200
            assert "secret" not in shown.text and "whsec_" not in shown.text

        admin = await connect(ADMIN, migrated)
        try:
            row = await admin.fetchrow("SELECT * FROM webhooks.endpoints WHERE tenant_id = $1", acme.tenant_id)
            events = await admin.fetch("SELECT details::text FROM audit.events WHERE action LIKE 'webhook.%'")
        finally:
            await admin.close()
        for value in (*row.values(), *(event["details"] for event in events)):
            kept = value if isinstance(value, bytes) else str(value).encode()
            assert b"whsec_" not in kept and secret.encode() not in kept

    with_api(scenario)


def test_the_api_cannot_read_a_secret_and_one_opens_only_for_its_endpoint(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(w: World) -> None:
        first, second = await w.endpoint(), await w.endpoint()
        for column in ("secret", "secret_key", "previous_secret", "previous_secret_key"):
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with w.api.transaction(w.acme) as connection:
                    await connection.execute(text(f"SELECT {column} FROM webhooks.endpoints"))  # noqa: S608

        async with w.work.transaction(w.acme) as connection:
            query = text("SELECT secret, secret_key FROM webhooks.endpoints WHERE id = :id")
            row = (await connection.execute(query, {"id": first.endpoint.id})).one()
        sealed = SealedSecret(row[0], row[1])
        assert await w.box.open(w.acme, first.endpoint.id, sealed) == first.secret
        with pytest.raises(InvalidTag):
            await w.box.open(w.acme, second.endpoint.id, sealed)

    in_world(tenants, scenario)


def test_a_replaced_secret_signs_for_a_day_more(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        made = await w.endpoint()

        async def rotate() -> str:
            return await endpoints.rotate_secret(w.api, w.box, w.acme, made.endpoint.id, actor=ADMINISTRATOR)

        async def signers(*secrets: str) -> list[bool]:
            await w.happen()
            assert await w.send() == [Outcome.DELIVERED]
            return [signed_by(secret, w.receiver.requests[-1]) for secret in secrets]

        second = await rotate()
        assert await signers(made.secret, second) == [True, True]
        third = await rotate()
        assert await signers(made.secret, second, third) == [False, True, True]
        await w.change("UPDATE webhooks.endpoints SET previous_until = now() WHERE previous_until IS NOT NULL")
        assert await signers(second, third) == [False, True]

    in_world(tenants, scenario)


# ---- retries and the log ---------------------------------------------------------------------------------- #


def test_a_retry_has_a_new_time_and_the_same_event_id(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        made = await w.endpoint()
        w.receiver.fails = [Refused(503), Unanswered("connection_failed")]
        await w.happen()
        assert await w.send() == [Outcome.DEFERRED]
        assert await w.log() == [("pending", 1, 503, "http_status")]
        assert await w.send() == []  # not before its wait is over
        for outcome in (Outcome.NO_ANSWER, Outcome.DELIVERED):
            w.now += 60
            await w.make_due()
            assert await w.send() == [outcome]
        assert await w.log() == [("delivered", 3, 204, None)]

        assert len({body for _, _, body in w.receiver.requests}) == 1  # the same id: the receiver knows a repeat
        times = [headers["Horizon-Signature"].split(",")[0] for _, headers, _ in w.receiver.requests]
        assert times == ["t=1798200000", "t=1798200060", "t=1798200120"]
        assert all(signed_by(made.secret, one) for one in w.receiver.requests)

    in_world(tenants, scenario)


def test_the_last_attempt_ends_the_delivery(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        made = await w.endpoint()
        w.receiver.fails = [Refused(500)] * MAX_ATTEMPTS
        await w.happen()
        waits = []
        for _ in range(MAX_ATTEMPTS):
            [outcome] = await w.send()
            [one], _ = await endpoints.list_deliveries(w.api, w.acme, PAGE, endpoint_id=made.endpoint.id)
            if one.next_attempt_at is not None:
                waits.append(round((one.next_attempt_at - datetime.now(UTC)).total_seconds() / 60))
            await w.make_due()
        assert outcome is Outcome.FAILED
        assert waits == [1, 5, 15, 60, 180, 360, 720]
        assert await w.send() == []
        assert await w.log() == [("failed", MAX_ATTEMPTS, 500, "http_status")]
        found = await endpoints.get_endpoint(w.api, w.acme, made.endpoint.id)
        assert found.failing_since is not None and found.disabled_at is None  # one bad day is not enough

    in_world(tenants, scenario)


def test_a_worker_that_dies_while_it_sends_leaves_the_delivery_for_later_and_not_for_ever(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(w: World) -> None:
        await w.endpoint()
        w.receiver.fails = [RuntimeError("the process died")] * MAX_ATTEMPTS
        await w.happen()
        for attempt in range(1, MAX_ATTEMPTS + 1):
            with pytest.raises(RuntimeError):
                await w.send()
            assert await w.log() == [("pending", attempt, None, None)]  # counted before it was sent
            assert await w.send() == []  # a retried activity does not send it again at once
            await w.make_due()
        assert await w.send() == [Outcome.FAILED]
        assert await w.log() == [("failed", MAX_ATTEMPTS, None, "interrupted")]
        assert len(w.receiver.requests) == MAX_ATTEMPTS

    in_world(tenants, scenario)


def test_a_key_service_that_is_down_costs_no_attempt(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.endpoint()
        await w.happen()
        await w.change("UPDATE webhooks.endpoints SET secret_key = '\\x00'")
        with pytest.raises(Exception, match="."):  # whatever the key service raises
            await w.send()
        assert (await w.log(), w.receiver.requests) == ([("pending", 0, None, None)], [])

    in_world(tenants, scenario)


def test_old_events_are_not_sent_after_a_long_outage(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.endpoint()
        await w.happen()
        await w.change("UPDATE webhooks.deliveries SET created_at = now() - interval '49 hours'")
        assert await w.send() == [Outcome.FAILED]
        assert (await w.log(), w.receiver.requests) == ([("failed", 0, None, "expired")], [])

    in_world(tenants, scenario)


def test_two_senders_send_one_request(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.endpoint()
        await w.happen()
        [(delivery_id, _)] = await delivery.due(w.work, w.acme)
        assert sorted(await asyncio.gather(*(w.attempt(delivery_id) for _ in "12"))) == ["delivered", "not_due"]
        assert len(w.receiver.requests) == 1
        await w.happen()
        [(delivery_id, _)] = await delivery.due(w.work, w.acme)
        assert await w.attempt(delivery_id, w.globex) is Outcome.NOT_DUE  # another tenant's is not there

    in_world(tenants, scenario)


# ---- endpoints that fail or are gone ---------------------------------------------------------------------- #


def test_an_endpoint_that_keeps_failing_is_switched_off_until_an_admin_switches_it_on(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(w: World) -> None:
        bad, good = await w.endpoint(), await w.endpoint("https://good.example.com/")

        async def last_attempt(error: SendError | None) -> None:
            """An event whose delivery to `bad` has one attempt left, and another that waits."""
            await w.change("UPDATE webhooks.deliveries SET next_attempt_at = 'infinity' WHERE status = 'pending'")
            event_id = await w.happen()
            await w.change(
                "UPDATE webhooks.deliveries SET attempts = :last WHERE endpoint_id = :id AND event_id = :event",
                last=MAX_ATTEMPTS - 1,
                id=bad.endpoint.id,
                event=event_id,
            )
            w.receiver.fails = [] if error is None else [error]
            due = {endpoint_id: one for one, endpoint_id in await delivery.due(w.work, w.acme)}
            await w.attempt(due[bad.endpoint.id])
            await w.attempt(due[good.endpoint.id])

        async def state() -> tuple[bool, bool]:
            found = await endpoints.get_endpoint(w.api, w.acme, bad.endpoint.id)
            return found.failing_since is not None, found.disabled_at is not None

        async def days_pass(days: int) -> None:
            await w.change(
                "UPDATE webhooks.endpoints SET failing_since = failing_since - make_interval(days => :d)", d=days
            )

        await last_attempt(Refused(500))
        assert await state() == (True, False)
        await days_pass(4)
        await last_attempt(None)  # a success starts the count again
        assert await state() == (False, False)
        await last_attempt(Refused(500))
        await days_pass(2)
        await last_attempt(Refused(500))
        assert await state() == (True, False)
        await days_pass(1)
        await w.happen()  # waits, and ends with the endpoint
        await last_attempt(Unanswered("timeout"))
        assert await state() == (True, True)

        found, _ = await endpoints.list_deliveries(w.api, w.acme, PAGE, endpoint_id=bad.endpoint.id)
        assert [one.error_code for one in found[:2]] == ["timeout", "webhook_disabled"]
        assert not [one for one in found if one.finished_at is None]
        assert (await endpoints.get_endpoint(w.api, w.acme, good.endpoint.id)).disabled_at is None
        await w.happen()
        assert len((await endpoints.list_deliveries(w.api, w.acme, PAGE, endpoint_id=bad.endpoint.id))[0]) == len(found)

        for _ in "12":  # the second time changes nothing
            on = await endpoints.enable_endpoint(w.api, w.acme, bad.endpoint.id, actor=ADMINISTRATOR)
            assert (on.failing_since, on.disabled_at) == (None, None)
        assert await w.audited() == [
            ("webhook.created", "user"),
            ("webhook.created", "user"),
            ("webhook.disabled", "system"),
            ("webhook.enabled", "user"),
        ]

    in_world(tenants, scenario)


def test_a_deleted_endpoint_gets_nothing_more(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        made = await w.endpoint()
        await w.happen()
        [(delivery_id, _)] = await delivery.due(w.work, w.acme)
        with pytest.raises(WebhookNotFound):
            await endpoints.delete_endpoint(w.api, w.globex, made.endpoint.id, actor=ADMINISTRATOR)
        await endpoints.delete_endpoint(w.api, w.acme, made.endpoint.id, actor=ADMINISTRATOR)
        assert await w.attempt(delivery_id) is Outcome.NOT_DUE
        await w.happen()
        assert (await w.log(), w.receiver.requests) == ([], [])

    in_world(tenants, scenario)


def test_a_tenant_has_a_limited_number_of_endpoints(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        made = await asyncio.gather(*(w.endpoint() for _ in range(MAX_ENDPOINTS + 2)), return_exceptions=True)
        assert [type(one) for one in made].count(WebhookLimitReached) == 2
        await w.endpoint(tenant=w.globex)

    in_world(tenants, scenario)


# ---- the schedule and the workflow ------------------------------------------------------------------------ #


def test_the_scheduler_sends_what_is_due_passes_over_a_silent_endpoint_and_removes_the_old(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = f"test-webhooks-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(starter, "WEBHOOKS_TASK_QUEUE", queue)
    monkeypatch.setattr(delivery, "BATCH", 3)  # the silent endpoint stays silent over several batches

    async def scenario(w: World) -> None:
        client = await connect(load_settings())
        runs = StartedRuns.in_postgres(w.api)
        looked: list[datetime | None] = []

        async def look(context: TenantContext, item: str, _due: datetime, now: datetime) -> datetime | None:
            looked.append(await webhooks.start_due_webhooks(client, grants(), runs, w.api, context, item, now))
            return looked[-1]

        async def tick() -> None:
            """The scheduler's next look at acme, and the workflow it starts, if any, to its end."""
            await asyncio.sleep(1.05)  # a grant drives one run, and is named by its second
            await w.change("UPDATE core.due_work SET due_at = now() WHERE kind = 'webhook-delivery'")
            assert (await run_due(w.api.engine, {webhooks.WEBHOOK_KIND: look})).failed == 0
            handle = client.get_workflow_handle(workflow_id(str(w.acme.tenant_id), webhooks.WEBHOOK_KIND, "deliveries"))
            await handle.result()

        silent = "https://silent.example.com/"
        await w.endpoint(silent)
        await w.endpoint()
        broken = (await w.endpoint("https://broken.example.com/")).endpoint.id
        await w.change("UPDATE webhooks.endpoints SET secret = '\\x00' || secret WHERE id = :id", id=broken)
        for _ in range(4):
            await w.happen()
        w.receiver.silent = {silent}
        async with Worker(
            client,
            task_queue=queue,
            workflows=list(webhooks.WORKFLOWS),
            activities=list(webhooks.delivery_activities(w.work, w.keys, w.receiver)),
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(w.work))],
        ):
            await tick()
            urls = [url for url, *_ in w.receiver.requests]
            # One timeout, nothing for the endpoint whose secret does not open, and the third got it all.
            assert (urls.count(silent), urls.count(URL), len(urls)) == (1, 4, 5)
            await endpoints.delete_endpoint(w.api, w.acme, broken, actor=ADMINISTRATOR)
            w.receiver.silent = set()
            await w.make_due()
            await tick()
            assert [row[0] for row in await w.log()] == ["delivered"] * 8
            await tick()  # nothing is due: no workflow, and the next look is when the oldest delivery gets old
            last = looked[-1]
            assert last is not None and last > datetime.now(UTC) + RETENTION - timedelta(minutes=5)

            await w.change(
                "UPDATE webhooks.deliveries SET created_at = now() - interval '91 days' "
                "WHERE id <> (SELECT max(id::text)::uuid FROM webhooks.deliveries)"
            )
            await tick()
            assert len(await w.log()) == 1

    in_world(tenants, scenario)


# ---- the API ---------------------------------------------------------------------------------------------- #


def test_only_tenant_admins_manage_webhooks_and_only_their_own(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(http: httpx.AsyncClient) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        ana, bruno = signed_in(acme, "user-ana", "Ana", TENANT_ADMIN), signed_in(acme, "b", "Bruno", PLANNING_ADMIN)
        elsewhere = signed_in(globex, "user-ana", "Ana", TENANT_ADMIN)
        body = {"url": URL, "events": ["forecast_run.completed", "plan_version.published"]}

        made = (await http.post("/v1/webhooks", json=body, headers=ana)).json()
        path = f"/v1/webhooks/{made['id']}"
        assert {name: made[name] for name in ("url", "events", "created_by", "failing_since", "disabled_at")} == {
            **body,
            "created_by": "user-ana",
            "failing_since": None,
            "disabled_at": None,
        }
        listed = (await http.get("/v1/webhooks", headers=ana)).json()["items"]
        assert listed == [{name: value for name, value in made.items() if name != "secret"}]
        assert (await http.get("/v1/webhooks", headers=elsewhere)).json()["items"] == []
        log = f"/v1/webhook-deliveries?webhook_id={made['id']}"
        assert (await http.get(log, headers=ana)).json() == {"items": [], "next_cursor": None}

        calls = [("GET", path), ("POST", f"{path}:rotate-secret"), ("POST", f"{path}:enable"), ("DELETE", path)]
        for method, where in (*calls, ("GET", log)):
            refused = await http.request(method, where, headers=bruno)
            assert (refused.status_code, refused.json()["code"]) == (403, "forbidden")
            missing = await http.request(method, where, headers=elsewhere)
            if where == log:  # a filter that matches nothing
                assert missing.json()["items"] == []
                continue
            assert (missing.status_code, missing.json()["code"]) == (404, "webhook_not_found")
        for bad, code in (
            ({**body, "url": "https://10.0.0.1/"}, "invalid_webhook_url"),
            ({**body, "events": []}, "validation_failed"),
            ({**body, "events": ["forecast_run.failed"] * 2}, "validation_failed"),
            ({**body, "events": ["recommendation.created"]}, "validation_failed"),
        ):
            refused = await http.post("/v1/webhooks", json=bad, headers=ana)
            assert (refused.status_code, refused.json()["code"]) == (422, code)
        assert [(await http.request(*call, headers=ana)).status_code for call in calls] == [200, 200, 200, 204]
        assert (await http.get(path, headers=ana)).status_code == 404

    with_api(scenario)
