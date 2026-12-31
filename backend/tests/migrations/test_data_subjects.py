"""Answering a user who asks for their data (issue #465, ADR-0027) on a migrated throwaway database, with the identity
provider in memory: what an export holds, what a correction and a deletion change, and a stop at each step. The real
Keycloak is in test_data_subjects_access.py. Run `make up` first."""

from __future__ import annotations

import asyncio
import json
import traceback
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest
from members_support import InMemoryDirectory, User
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_ingestion import new_tenant, runtime

from horizon.core.db_roles import ADMIN, API, SUBJECT
from horizon.core.http.pagination import PageParams
from horizon.core.operator import operator_context
from horizon.core.personal_data import USER_DATA, OnDeletion
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application import data_subjects

pytestmark = pytest.mark.integration
ACTOR = audit.Actor.operator("test")
Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
SHA = "0" * 64
# Texts someone typed: the customer's to answer (ADR-0027).
WRITTEN = {("planning.adjustments", "reason"), ("planning.comments", "body")}


class Directory(InMemoryDirectory):
    """The members' directory, with accounts that can be read whole, corrected and deleted."""

    async def tenant_organizations(self) -> list[tenancy.Organization]:
        return list(self.organizations.values())

    async def account_data(self, user_id: UUID) -> Mapping[str, object]:
        user = self._user(user_id)
        return {"id": str(user.id), "email": user.email}

    async def correct_account(self, user_id: UUID, correction: tenancy.Correction) -> None:
        self._call("correct_account")
        if correction.email is not None:
            self._user(user_id).email = correction.email

    async def end_sessions(self, user_id: UUID) -> None:
        self._call("end_sessions")
        await super().end_sessions(user_id)

    async def delete_account(self, user_id: UUID) -> None:
        self._call("delete_account")
        self.users.pop(user_id, None)


class Stage:
    """Three tenants: the user is a member of two and left the third. Someone else is in each place too."""

    def __init__(self, tenants: list[TenantContext], subject: UnitOfWork, api: UnitOfWork, root: asyncpg.Connection):
        self.acme, self.beta, self.former = tenants
        self.tenants, self.subject, self.api, self.root = tenants, subject, api, root
        self.directory = Directory(*(each.tenant_id for each in tenants))
        both = (self.acme.tenant_id, self.beta.tenant_id)
        self.ana = self.directory.user("ana@example.test", *both, roles={"viewer"})
        self.bruno = self.directory.user("bruno@example.test", *both, roles={"tenant-admin"})

    async def seed(self) -> None:
        for tenant in self.tenants:
            for user, other in ((self.ana, self.bruno), (self.bruno, self.ana)):
                await seed(self.root, tenant.tenant_id, user, other, listed=tenant is not self.former)

    async def delete(self, email: str = "ana@example.test", user: UUID | None = None, **options: Any) -> Any:  # noqa: ANN401
        async def pause(seconds: float) -> None:
            assert seconds >= 300, "an access token lives for 5 minutes with the clock skew"

        return await tenancy.delete_user(
            self.subject,
            user_id=user or self.ana.id,
            email=email,
            reference="DSR-1",
            leave_without_admin=options.get("leave_without_admin", False),
            actor=ACTOR,
            directory=options.get("directory", self.directory),
            contexts=operator_context,
            pause=options.get("pause", pause),
        )

    async def correct(self, user: User | None = None, **values: str) -> list[UUID]:
        return await tenancy.correct_user(
            self.subject,
            user_id=(user or self.ana).id,
            correction=tenancy.correction_of(values),
            reference="DSR-1",
            actor=ACTOR,
            directory=self.directory,
            contexts=operator_context,
        )

    async def export(self) -> tenancy.Export:
        return await tenancy.export_user(
            self.subject,
            user_id=self.ana.id,
            reference="DSR-1",
            actor=ACTOR,
            directory=self.directory,
            contexts=operator_context,
        )

    async def recorded(self, tenant: TenantContext) -> list[tuple[str, dict[str, Any]]]:
        wanted = audit.EventFilter(actor_id="test")
        found, _ = await audit.list_events(self.api, tenant, wanted, PageParams(limit=50, cursor=None))
        return [(each.action, dict(each.details)) for each in reversed(found) if each.target_type == "user"]

    async def rows(self, user: User) -> dict[tuple[str, str], int]:
        """Where a row of any table names the user or their address, and in which column: read as the superuser."""
        found: dict[tuple[str, str], int] = {}
        tables = await self.root.fetch(
            "SELECT n.nspname AS s, c.relname AS t FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND n.nspname NOT LIKE 'pg\\_%' "
            "AND n.nspname <> 'information_schema'"
        )
        for table in tables:
            name = f"{table['s']}.{table['t']}"
            for row in await self.root.fetch(f'SELECT * FROM "{table["s"]}"."{table["t"]}"'):  # noqa: S608
                for column, value in row.items():
                    if str(user.id) in str(value) or user.email in str(value):
                        found[name, column] = found.get((name, column), 0) + 1
        return found


async def seed(root: asyncpg.Connection, tenant: UUID, user: User, other: User, *, listed: bool) -> None:
    """A row of the user in every place of USER_DATA; `other` takes part where two people do."""
    me, them, member, notice, run, version, edited = (str(user.id), str(other.id), *(uuid4() for _ in range(5)))

    async def put(table: str, **values: object) -> None:
        names = ", ".join(values)
        marks = ", ".join(f"${number}" for number in range(2, len(values) + 2))
        await root.execute(f"INSERT INTO {table} (tenant_id, {names}) VALUES ($1, {marks})", tenant, *values.values())  # noqa: S608

    if listed:
        await put("tenancy.members", id=member, user_id=me, email=user.email, roles=["viewer"], state="active")
        await put(
            "tenancy.member_changes",
            **{"id": uuid4(), "member_id": member, "kind": "invite", "email": user.email, "locale": "en"},
            **{"roles": ["viewer"], "requested_by": them},
        )
    # The row names the account in the tenants they are a member of, and only the address in the one they left.
    provisioned = {"user_name": user.email, "address": user.email, "email": user.email, "active": True}
    known = {"account_id": me} if listed else {}
    directory_id, group = uuid4(), uuid4()
    await put("tenancy.scim_users", id=directory_id, **provisioned, **known, given_name="Synthetic")
    await put("tenancy.scim_groups", id=group, display_name=f"Synthetic group {group}")
    await put("tenancy.scim_group_members", group_id=group, user_id=directory_id)
    await put("tenancy.scim_group_changes", user_id=directory_id, left_roles=["viewer"], joined_roles=[])
    await put("identity.user_preferences", user_id=me, locale="en")
    await put("notifications.preferences", user_id=me, kind="run_completed", in_app=True, mail=False)
    await put("notifications.notices", id=notice, user_id=me, kind="run_completed", run_id=run, scope="s", in_app=True)
    await put("notifications.deliveries", notice_id=notice)
    scope = f"s-{member.hex[:8]}"
    await put("forecasting.run_schedules", scope=scope, every="daily", at_time=time(12), time_zone="UTC", saved_by=me)
    fixed = {"scope": scope, "snapshot_id": uuid4(), "as_of": date(2026, 1, 1), "horizon": 1, "configuration": "{}"}
    await put(
        "forecasting.runs", id=run, **fixed, configuration_sha256=SHA, code_version="secret of the run", requested_by=me
    )
    await root.execute(
        "INSERT INTO planning.plan_versions (tenant_id, id, scope, version, name, run_id, created_by, status, "
        "submitted_at, submitted_by, published_at, published_by, frozen_at, frozen_by) "
        "VALUES ($1, $2, $3, 1, 'secret of the plan', $4, $5, 'frozen', now(), $5, now(), $5, now(), $5)",
        *(tenant, version, scope, run, me),
    )
    edit = {"seq": 1, "base_seq": 0, "operation": "delta", "value": 1.0, "scope": "[]"}
    period = {"first_period": date(2026, 1, 1), "last_period": date(2026, 1, 1)}
    await put(
        "planning.adjustments",
        **{"id": edited, "plan_version_id": version, "reason": f"secret: {other.email}", "created_by": me},
        **edit,
        **period,
    )
    comment = {"id": uuid4(), "plan_version_id": version, "adjustment_id": edited, "created_by": me}
    await put("planning.comments", **comment, body=f"secret: {other.email}, see @[1]")
    await put("planning.comment_mentions", comment_id=comment["id"], place=1, user_id=them)
    bought = {"plan_version_id": version, "run_id": run, "edits_seq": 0}
    calculation, day = uuid4(), date(2026, 1, 1)
    ended = {"status": "failed", "error_code": "calculation_failed", "finished_at": datetime.now(UTC)}
    simulated = {"run_id": run, "scope": "{}", "changes": "[]"}
    await put("inventory.policy_simulations", id=uuid4(), **simulated, **ended, created_by=me)
    await put("inventory.replenishment_calculations", id=calculation, **bought, **ended, created_by=me)
    await put(
        "inventory.recommendations",
        **{"id": uuid4(), "calculation_id": calculation, "state": "accepted", "urgency": 0, "item_code": "secret"},
        **{
            "location_code": "L1",
            "order_date": day,
            "lead_time_days": 1.0,
            "review_days": 7.0,
            "expected_receipt": day,
            "need": 1.0,
        },
        **{"quantity": 1.0, "suggested_quantity": 1.0, "position": 0.0, "reorder_point": 1.0, "order_up_to": 1.0},
        **{"below_reorder_point": True, "decided_at": datetime.now(UTC), "decided_by": me},
    )
    await put("inventory.purchase_releases", id=uuid4(), created_by=me, lines=1)
    await put("inventory.supply_networks", version=uuid4().int % 2**30 + 1, created_by=me, locations=0)
    review = {"plan_version_id": version, "round": 1}
    await put("planning.demand_reviews", **review, due_at=datetime.now(UTC), set_by=me)
    await put("planning.demand_review_owners", **review, user_id=me)
    await put("planning.demand_review_sign_offs", **review, seq=1, user_id=me)
    cycle, now = {"cycle_id": uuid4(), "stage": "demand"}, datetime.now(UTC)
    await put("sop.cycles", id=cycle["cycle_id"], scope=scope, month=day, created_by=me)
    await put("sop.stages", **cycle, due_at=now, passed_at=now, passed_by=me)
    await put("sop.stage_owners", **cycle, user_id=me)
    ended_task = {"status": "done", "ended_at": now, "ended_by": me}
    await put("sop.tasks", id=uuid4(), **cycle, title="secret of the task", assignee=me, created_by=me, **ended_task)
    await put("sop.stage_moves", id=uuid4(), **cycle, kind="reopened", round=1, reason="secret: a reason", made_by=me)
    await put(
        "planning.plan_accuracy", plan_version_id=version, snapshot_version=1, first_period=date(2026, 1, 5), periods=1
    )
    compared = {"plan_version_id": version, "demand_type": "", "hierarchy": "", "level": 0}
    await put("planning.fva_results", **compared, adjuster=me, gained=[1.0])
    key = {"name": "secret of the key", "secret_sha256": b"0" * 32, "permissions": ["data.read"]}
    await put("identity.api_keys", id=uuid4(), **key, created_by=me, expires_at=datetime.now(UTC) + timedelta(days=30))
    hook = {
        "url": "https://secret.example.test",
        "events": ["plan_version.published"],
        "secret": b"0" * 40,
        "secret_key": b"0",
    }
    await put("webhooks.endpoints", id=uuid4(), **hook, created_by=me)
    supplier, access, share, copy = (uuid4() for _ in range(4))
    # As the one who let a supplier in, and as somebody who came in for one: nobody is both, but the rows are the same.
    now = datetime.now(UTC)
    ended_here = {"ended_by": me, "ended_at": now}
    await put("suppliers.suppliers", id=supplier, code="secret", name="secret", created_by=me, **ended_here)
    came_in = {"supplier_id": supplier, "email": user.email, "locale": "en", "person_id": me, "accepted_at": now}
    times = {"invited_at": now, "answer_by": now, "mailed_at": now, "ends_at": now + timedelta(days=30)}
    if not listed:  # it has ended there, and the address went with it
        came_in |= {"email": None, "ended_at": now}
    await put("suppliers.people", id=access, **came_in, **times, invited_by=me)
    gone = {"supplier_id": supplier, "email": None, "locale": "en", "invited_by": me, **ended_here}
    await put("suppliers.people", id=uuid4(), **gone, **{**times, "mailed_at": None})
    if listed:
        await put("suppliers.directory", person_id=me)
    shared = {"supplier_id": supplier, "name": "secret", "scope": "s", "by_location": False, "periods": 1, "lines": 1}
    await put("suppliers.shares", id=share, **shared, created_by=me, changed_by=me, changed_at=now, **ended_here)
    sent = {"share_id": share, "supplier_id": supplier, "share_revision": 1, "name": "secret", "by_location": False}
    sent |= {"plan_version_id": version, "plan_published_at": now, "edits_seq": 0, "status": "withdrawn", "lines": 1}
    sent |= {"starts": [date(2026, 1, 1), date(2026, 1, 8)], "missing": [], "requested_by": me}
    await put("suppliers.copies", id=copy, **sent, sent_by=me, sent_at=now, closed_by=me, closed_at=now)
    await put("suppliers.copy_openings", copy_id=copy, person=access, opened_at=now)
    asked = {"requested_by": "of the platform", "reason": "secret of the access", "hours": 1}
    asked |= dict.fromkeys(("requested_at", "answer_by", "answered_at", "ends_at", "ended_at"), datetime.now(UTC))
    answered = {"answer": "approved", "answered_by": me, "ended_by_user": me}
    await put("tenancy.support_accesses", id=uuid4(), **asked, **answered)
    await put(
        "core.outbox", event_id=uuid4(), topic="forecasting.run_completed", payload=json.dumps({"requested_by": me})
    )
    event = {"actor_type": "user", "ip": "192.0.2.7" if user.email.startswith("ana") else "198.51.100.9"}
    event |= {"address_salt": b"0" * 32, "address_proof": b"0" * 32}  # the trigger that makes them is off here
    agent = "browser of " + user.email.split("@")[0]
    for target_type, target_id in (("forecast_run", str(run)), ("user", them), ("member", str(uuid4()))):
        target = {"target_type": target_type, "target_id": target_id}
        details = json.dumps({"roles_before": f"of {target_type}"})
        await put(
            "audit.events", id=uuid4(), actor_id=me, action="a.b", **target, details=details, user_agent=agent, **event
        )


def on_stage(database: str, connect: Connect, scenario: Callable[[Stage], Awaitable[None]]) -> None:
    async def main() -> None:
        tenants: list[TenantContext] = []
        for name in ("acme", "beta", "former"):
            await new_tenant(tenants, name)
        root = await connect(ADMIN, database)
        try:
            await root.execute("SET session_replication_role = replica")  # rows without the ones they point to
            async with runtime(SUBJECT) as (subject, _), runtime(API) as (api, _):
                stage = Stage(tenants, subject, api, root)
                await stage.seed()
                await scenario(stage)
        finally:
            await root.close()

    asyncio.run(main())


@pytest.mark.whole
def test_an_export_has_everything_of_the_user_and_nothing_of_anybody_else(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        made = await stage.export()
        assert sorted(made.tenants) == sorted(each.tenant_id for each in stage.tenants)  # the one they left too
        content = json.dumps(made.document, default=str)
        for theirs in (str(stage.bruno.id), stage.bruno.email, "198.51.100.9", "browser of bruno", "secret"):
            assert theirs not in content, theirs
        for own in (str(stage.ana.id), stage.ana.email, "192.0.2.7", "browser of ana", "another user"):
            assert own in content, own
        tenants: Any = made.document["tenants"]
        assert [each["member"] for each in tenants] == [
            each.tenant_id != stage.former.tenant_id for each in stage.tenants
        ]
        readable = {each.purpose for each in USER_DATA if each.exports}
        assert {part["purpose"] for each in tenants for part in each["data"]} == readable
        for tenant in stage.tenants:
            ((action, details),) = await stage.recorded(tenant)
            assert (action, details["reference"]) == ("user.data_exported", "DSR-1") and details["rows"] > 10
            assert set(details) == {"reference", "rows"}

    on_stage(migrated, connect, scenario)


def test_a_deletion_leaves_the_user_only_where_the_declaration_says(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        others = await stage.rows(stage.bruno)
        named = {(each.table, column) for each in USER_DATA for column in each.holds}
        assert set(await stage.rows(stage.ana)) <= named | WRITTEN

        done = await stage.delete()

        assert sorted(done.tenants) == sorted(each.tenant_id for each in stage.tenants)
        assert stage.ana.id not in stage.directory.users and stage.ana.sessions_ended == 1
        kept = {
            (each.table, column) for each in USER_DATA if each.on_deletion is OnDeletion.KEEP for column in each.holds
        }
        left = await stage.rows(stage.ana)
        assert set(left) <= kept | WRITTEN
        assert ("audit.events", "actor_id") in left and ("planning.adjustments", "created_by") in left
        assert left["planning.comments", "created_by"] == 3
        after = await stage.rows(stage.bruno)
        assert after == others  # nobody else lost anything
        # What ana wrote names bruno still; what bruno wrote names ana no more, and has only the place of it.
        named = await stage.root.fetch("SELECT DISTINCT user_id FROM planning.comment_mentions")
        assert [row["user_id"] for row in named] == [str(stage.bruno.id)]
        assert stage.bruno.enabled and stage.bruno.sessions_ended == 0
        for tenant in stage.tenants:
            events = await stage.recorded(tenant)
            assert [action for action, _ in events] == ["user.data_deleted", "user.account_deleted"]
            assert events[0][1]["rows_deleted"] >= 3 and "@" not in str(events)

    on_stage(migrated, connect, scenario)


@pytest.mark.parametrize("step", ["end_sessions", "pause", "second tenant", "delete_account", "last events"])
def test_a_deletion_that_stopped_is_completed_by_the_same_command(
    migrated: str, connect: Connect, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    async def scenario(stage: Stage) -> None:
        async def fails(_: float) -> None:
            raise tenancy.IdentityProviderUnavailable("stopped")

        original, calls = data_subjects.record, 0

        async def record(*arguments: Any, **options: Any) -> None:  # noqa: ANN401
            nonlocal calls
            calls += 1
            if calls == {"second tenant": 2, "last events": 5}.get(step):
                raise tenancy.IdentityProviderUnavailable("stopped")
            await original(*arguments, **options)

        monkeypatch.setattr(data_subjects, "record", record)
        stage.directory.fail = [step]
        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await stage.delete(**({"pause": fails} if step == "pause" else {}))
        if step != "last events":
            assert not stage.ana.enabled, "locked out, and the account still there"
            assert stage.ana.id in stage.directory.users

        stage.directory.fail = []
        await stage.delete()
        assert stage.ana.id not in stage.directory.users
        assert ("tenancy.members", "email") not in await stage.rows(stage.ana)
        for tenant in stage.tenants:
            assert (await stage.recorded(tenant))[-1][0] == "user.account_deleted"

    on_stage(migrated, connect, scenario)


def test_what_a_last_token_writes_during_the_wait_is_deleted_too(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        async def writes(_: float) -> None:
            await stage.root.execute(
                "UPDATE identity.user_preferences SET locale = 'pt-BR' WHERE user_id = $1", str(stage.ana.id)
            )
            await stage.root.execute(
                "INSERT INTO notifications.preferences (tenant_id, user_id, kind, in_app, mail) "
                "VALUES ($1, $2, 'run_failed', true, true)",
                stage.acme.tenant_id,
                str(stage.ana.id),
            )

        await stage.delete(pause=writes)
        assert not {name for name, _ in await stage.rows(stage.ana)} & {
            "identity.user_preferences",
            "notifications.preferences",
        }

    on_stage(migrated, connect, scenario)


def test_a_deletion_is_refused_before_anything_changes(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        before = await stage.rows(stage.ana)
        with pytest.raises(tenancy.AccountEmailMismatch):
            await stage.delete("bruno@example.test")
        with pytest.raises(tenancy.UserNotFound):
            await stage.delete(user=uuid4())  # a mistyped id with the right address deletes nobody
        with pytest.raises(tenancy.LastTenantAdmin) as refused:
            await stage.delete("bruno@example.test", stage.bruno.id)
        assert str(stage.acme.tenant_id) in str(refused.value) and str(stage.beta.tenant_id) in str(refused.value)
        assert await stage.rows(stage.ana) == before
        assert stage.ana.enabled and stage.bruno.enabled and stage.bruno.sessions_ended == 0
        assert [await stage.recorded(tenant) for tenant in stage.tenants] == [[], [], []]

        done = await stage.delete("bruno@example.test", stage.bruno.id, leave_without_admin=True)
        assert sorted(done.without_admin) == sorted([stage.acme.tenant_id, stage.beta.tenant_id])
        assert (await stage.recorded(stage.acme))[0][1]["tenant_admins"] == "none left"

    on_stage(migrated, connect, scenario)


def test_an_admin_is_deleted_once_someone_else_is_one(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        stage.ana.roles.add("tenant-admin")
        assert (await stage.delete("bruno@example.test", stage.bruno.id)).without_admin == []

    on_stage(migrated, connect, scenario)


def test_rows_back_from_a_backup_are_deleted_without_the_account(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        del stage.directory.users[stage.ana.id]
        with pytest.raises(tenancy.AccountEmailMismatch):  # the tenant's list still has the address
            await stage.delete("bruno@example.test")
        assert (await stage.delete()).deleted > 0
        assert ("tenancy.members", "user_id") not in await stage.rows(stage.ana)
        assert ("tenancy.members", "user_id") in await stage.rows(stage.bruno)

    on_stage(migrated, connect, scenario)


def test_a_correction_reaches_every_tenant_and_names_no_value(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        old = stage.ana.email
        stage.directory.fail = ["correct_account"]
        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await stage.correct(email="ana.new@example.test")
        assert await stage.recorded(stage.acme) == []

        done = await stage.correct(email="ana.new@example.test", first_name="Ana")
        assert sorted(done) == sorted([stage.acme.tenant_id, stage.beta.tenant_id])
        assert stage.ana.email == "ana.new@example.test" and stage.ana.sessions_ended == 1
        listed = await stage.root.fetch("SELECT email FROM tenancy.members WHERE user_id = $1", str(stage.ana.id))
        assert [row["email"] for row in listed] == ["ana.new@example.test"] * 2
        assert not await stage.root.fetch("SELECT 1 FROM tenancy.member_changes WHERE email = $1", old)
        for tenant in (stage.acme, stage.beta):
            details = {"reference": "DSR-1", "fields": "email,first_name"}
            assert await stage.recorded(tenant) == [("user.corrected", details)]
        await stage.correct(first_name="Ana")
        assert stage.ana.sessions_ended == 1  # a name signs nobody out

    on_stage(migrated, connect, scenario)


@pytest.mark.parametrize("known_by", ["ana@example.test", "ana.silva@example.test"])
def test_a_corrected_member_is_still_found_by_the_companys_directory(
    migrated: str, connect: Connect, known_by: str
) -> None:
    """SCIM may know them by the old address only: without the account, nobody could shut them out there."""

    async def scenario(stage: Stage) -> None:
        await stage.root.execute("UPDATE tenancy.scim_users SET account_id = NULL")
        if known_by != "ana@example.test":  # their user name is the address they sign in with
            await stage.root.execute(
                "UPDATE tenancy.scim_users SET address = $1 WHERE address = 'ana@example.test'", known_by
            )
        await stage.correct(email="ana.new@example.test")
        for tenant in (stage.acme, stage.beta):
            rows = await stage.root.fetch(
                "SELECT address, account_id FROM tenancy.scim_users WHERE tenant_id = $1", tenant.tenant_id
            )
            assert {(row["address"], row["account_id"]) for row in rows} == {
                (known_by, str(stage.ana.id)),
                ("bruno@example.test", None),
            }

    on_stage(migrated, connect, scenario)


def test_a_correction_is_refused_before_anything_changes(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        with pytest.raises(tenancy.AddressTaken):  # another account
            await stage.correct(email="bruno@example.test")
        del stage.directory.users[stage.bruno.id]
        with pytest.raises(tenancy.AddressTaken):  # another member, whose account is gone
            await stage.correct(email="bruno@example.test")
        stage.ana.federated = True
        with pytest.raises(tenancy.FederatedUser):
            await stage.correct(first_name="Ana")
        with pytest.raises(tenancy.InvalidReference):
            await tenancy.export_user(
                stage.subject,
                user_id=stage.ana.id,
                reference="Ana Silva",
                actor=ACTOR,
                directory=stage.directory,
                contexts=operator_context,
            )
        assert stage.ana.email == "ana@example.test" and stage.ana.sessions_ended == 0
        assert [await stage.recorded(tenant) for tenant in stage.tenants] == [[], [], []]

    on_stage(migrated, connect, scenario)


def test_a_row_with_the_users_address_but_another_id_is_somebody_elses(migrated: str, connect: Connect) -> None:
    """A tenant's list can still have an address its owner gave up, and the user has now."""

    async def scenario(stage: Stage) -> None:
        stranger, member, tenant = str(uuid4()), uuid4(), stage.former.tenant_id
        await stage.root.execute(
            "INSERT INTO tenancy.members (tenant_id, id, user_id, email, roles, state) "
            "VALUES ($1, $2, $3, $4, '{approver}', 'active')",
            *(tenant, member, stranger, stage.ana.email),
        )
        await stage.root.execute(
            "INSERT INTO tenancy.member_changes (tenant_id, id, member_id, kind, email, locale, roles, requested_by) "
            "VALUES ($1, $2, $3, 'invite', $4, 'en', '{approver}', $5)",
            *(tenant, uuid4(), member, stage.ana.email, str(stage.bruno.id)),
        )
        assert "approver" not in json.dumps((await stage.export()).document, default=str)
        await stage.delete()
        assert await stage.root.fetchval("SELECT user_id FROM tenancy.members WHERE id = $1", member) == stranger
        kept = await stage.root.fetchval("SELECT email FROM tenancy.member_changes WHERE member_id = $1", member)
        assert kept == stage.ana.email

    on_stage(migrated, connect, scenario)


def test_an_export_has_what_was_done_to_a_membership_that_ended(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        old, tenant = uuid4(), stage.former.tenant_id
        await stage.root.execute(
            "INSERT INTO tenancy.member_changes (tenant_id, id, member_id, kind, requested_by) "
            "VALUES ($1, $2, $3, 'accept', $4)",
            *(tenant, uuid4(), old, str(stage.ana.id)),
        )
        await stage.root.execute(
            "INSERT INTO audit.events (tenant_id, id, actor_type, actor_id, action, target_type, target_id) "
            "VALUES ($1, $2, 'user', $3, 'member.removal_requested', 'member', $4)",
            *(tenant, uuid4(), str(stage.bruno.id), str(old)),
        )
        content = json.dumps((await stage.export()).document, default=str)
        assert "member.removal_requested" in content and str(stage.bruno.id) not in content

    on_stage(migrated, connect, scenario)


def test_a_notice_that_came_after_the_deletion_goes_with_the_same_command(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        await stage.delete()
        await stage.root.execute(
            "INSERT INTO notifications.notices (tenant_id, id, user_id, kind, run_id, scope, in_app) "
            "VALUES ($1, $2, $3, 'run_completed', $2, 's', true)",
            *(stage.acme.tenant_id, uuid4(), str(stage.ana.id)),
        )
        assert (await stage.delete()).deleted == 1
        assert ("notifications.notices", "user_id") not in await stage.rows(stage.ana)

    on_stage(migrated, connect, scenario)


def test_a_last_admin_is_named_also_by_the_command_that_completes(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        async def fails(_: float) -> None:
            raise tenancy.IdentityProviderUnavailable("stopped")

        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await stage.delete("bruno@example.test", stage.bruno.id, leave_without_admin=True, pause=fails)
        done = await stage.delete("bruno@example.test", stage.bruno.id, leave_without_admin=True)
        assert sorted(done.without_admin) == sorted([stage.acme.tenant_id, stage.beta.tenant_id])
        assert (await stage.recorded(stage.beta))[0][1]["tenant_admins"] == "none left"

    on_stage(migrated, connect, scenario)


def test_a_correction_that_stopped_still_ends_the_sessions(
    migrated: str, connect: Connect, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(stage: Stage) -> None:
        stage.directory.fail = ["end_sessions"]
        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await stage.correct(email="ana.new@example.test")
        assert stage.ana.sessions_ended == 0
        await stage.correct(email="ana.new@example.test")
        assert stage.ana.sessions_ended == 1

        async def nobody(*_: object, **_of: object) -> bool:  # another member gets the address after the check
            return False

        monkeypatch.setattr(data_subjects, "address_of_another", nobody)
        del stage.directory.users[stage.bruno.id]
        with pytest.raises(tenancy.AddressTaken) as refused:
            await stage.correct(email="bruno@example.test")
        shown = "".join(traceback.format_exception(refused.value))
        assert "bruno@example.test" not in shown.replace('correct(email="bruno@example.test")', "")

    on_stage(migrated, connect, scenario)


REFUSED = (
    "SELECT reason FROM planning.adjustments",
    "SELECT name FROM planning.plan_versions",
    "SELECT configuration FROM forecasting.runs",
    "SELECT secret_sha256 FROM identity.api_keys",
    "SELECT payload FROM core.outbox",
    "DELETE FROM audit.events",
    "UPDATE audit.events SET actor_id = 'x'",
    "UPDATE tenancy.members SET roles = '{tenant-admin}'",
    "UPDATE planning.adjustments SET created_by = 'x'",
)


def test_the_role_reads_no_business_value_and_changes_no_record(migrated: str, connect: Connect) -> None:
    async def scenario(stage: Stage) -> None:
        for statement in REFUSED:
            with pytest.raises(DBAPIError, match="permission denied"):
                async with stage.subject.transaction(stage.acme) as connection:
                    await connection.execute(text(statement))
        async with stage.subject.transaction(stage.acme) as connection:  # and sees one tenant at a time
            found = await connection.execute(text("SELECT DISTINCT tenant_id FROM audit.events"))
            assert list(found.scalars()) == [stage.acme.tenant_id]

    on_stage(migrated, connect, scenario)
