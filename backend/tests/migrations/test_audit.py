"""The audit log (issue #10), on a migrated throwaway database and the local stack: an event is written with its
change or not at all, each action leaves one event, the runtimes cannot alter the log, and a tenant's
administrators read their own tenant's events over HTTP.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
import pytest
from sqlalchemy.exc import DBAPIError
from test_ingestion import ACTOR, CSV, MB, SD2_MAPPING, RecordingStarter, new_tenant, runtime
from test_ingestion import uploaded as uploaded_by_service
from test_upload_routes import Api, mapping_body, until, uploaded, with_api

from horizon.core.db_roles import ADMIN, API, OWNER, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application.processing import inspect_upload, stage_batch
from horizon.modules.ingestion.application.quality import validate_batch
from horizon.modules.ingestion.application.uploads import request_upload_in

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
READER = ("tenant-admin",)
EVENTS = "/v1/audit-events"


async def events_of(context: TenantContext) -> list[audit.Event]:
    """Every event of the tenant, the oldest first."""
    async with runtime(API) as (work, _):
        events, _ = await audit.list_events(work, context, audit.EventFilter(), PageParams(1000, None))
    return events[::-1]


async def execute(connect: Connect, role: str, database: str, *statements: str) -> None:
    connection = await connect(role, database)
    try:
        for statement in statements:
            await connection.execute(statement)
    finally:
        await connection.close()


def test_a_change_that_rolls_back_leaves_no_event(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> list[str]:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, storage):
            with pytest.raises(RuntimeError, match="after the change"):
                async with work.transaction(acme) as connection:
                    await request_upload_in(
                        connection,
                        storage,
                        acme,
                        filename="a.csv",
                        content_type=CSV,
                        size=10,
                        max_bytes=MB,
                        actor=ACTOR,
                    )
                    raise RuntimeError("after the change")
        return [event.action for event in await events_of(acme)]

    assert asyncio.run(scenario()) == ["tenant.created"]


def test_a_change_whose_event_cannot_be_written_rolls_back(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> int:
        acme = await new_tenant(tenants, "acme")
        await execute(connect, OWNER, migrated, "REVOKE INSERT ON audit.events FROM api_rt")
        async with runtime(API) as (work, storage):
            with pytest.raises(DBAPIError, match="permission denied"):
                await ingestion.request_upload(
                    work, storage, acme, filename="a.csv", content_type=CSV, size=10, max_bytes=MB, actor=ACTOR
                )
        admin = await connect(ADMIN, migrated)
        try:
            return int(await admin.fetchval("SELECT count(*) FROM ingestion.uploads"))
        finally:
            await admin.close()

    assert asyncio.run(scenario()) == 0


def test_repeating_an_action_that_changes_nothing_records_nothing(
    migrated: str, tenants: list[TenantContext], sd2: bytes
) -> None:
    async def scenario() -> list[str]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded_by_service(acme, sd2)
        async with runtime(API) as (work, _):
            for _ in range(2):
                await ingestion.save_mapping(work, acme, upload.id, SD2_MAPPING, actor=ACTOR)
            for _ in range(2):
                batch = await ingestion.start_ingestion(
                    work, RecordingStarter(), acme, upload.id, dataset=SD2_MAPPING.dataset, actor=ACTOR
                )
        async with runtime(WORKER) as (work, storage):
            # Concurrent attempts, as when a worker is slow and Temporal starts the activity again.
            await asyncio.gather(*(inspect_upload(work, storage, acme, upload.id, actor=ACTOR) for _ in range(2)))
            await asyncio.gather(*(stage_batch(work, storage, acme, batch.id, actor=ACTOR) for _ in range(2)))
            await asyncio.gather(*(validate_batch(work, storage, acme, batch.id, actor=ACTOR) for _ in range(2)))
        return [event.action for event in await events_of(acme)]

    assert asyncio.run(scenario()) == [
        "tenant.created",
        "upload.requested",
        "upload.inspected",
        "mapping.saved",
        "batch.created",
        "batch.staged",
        "batch.validated",
    ]


def test_a_refused_file_and_a_failed_batch_are_recorded(
    migrated: str, tenants: list[TenantContext], sd2: bytes
) -> None:
    async def scenario() -> list[audit.Event]:
        acme = await new_tenant(tenants, "acme")
        await uploaded_by_service(acme, b"\x00\x01\x02 not a table")
        upload = await uploaded_by_service(acme, sd2)
        wrong = ingestion.ColumnMapping(
            dataset=SD2_MAPPING.dataset,
            columns={**SD2_MAPPING.columns, "quantity": "D2_COD"},  # codes where numbers belong
            constants=SD2_MAPPING.constants,
            options=SD2_MAPPING.options,
            grain=SD2_MAPPING.grain,
        )
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, upload.id, wrong, actor=ACTOR)
            batch = await ingestion.start_ingestion(
                work, RecordingStarter(), acme, upload.id, dataset=wrong.dataset, actor=ACTOR
            )
        async with runtime(WORKER) as (work, storage):
            await stage_batch(work, storage, acme, batch.id, actor=ACTOR)
        return await events_of(acme)

    events = asyncio.run(scenario())
    assert [event.action for event in events if event.action in ("upload.rejected", "batch.failed")] == [
        "upload.rejected",
        "batch.failed",
    ]
    rejected = next(event for event in events if event.action == "upload.rejected")
    assert set(rejected.details) == {"rejection"}, "the reason's code, not what the file held"


def test_the_runtimes_cannot_alter_the_log(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> tuple[list[str], list[str], int]:
        acme = await new_tenant(tenants, "acme")
        admin = await connect(ADMIN, migrated)
        try:
            partitions = [
                row[0]
                for row in await admin.fetch(
                    "SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = 'audit.events'::regclass"
                )
            ]
        finally:
            await admin.close()
        allowed: list[str] = []
        for role in (API, WORKER):
            connection = await connect(role, migrated)
            try:
                await connection.execute("SELECT set_config('app.tenant_id', $1, false)", str(acme.tenant_id))
                for table in ("audit.events", *partitions):
                    for statement in (
                        f"UPDATE {table} SET actor_id = 'someone'",  # noqa: S608 - names from the catalog
                        f"DELETE FROM {table}",  # noqa: S608
                        f"TRUNCATE {table}",
                        f"SELECT id FROM {table}",  # noqa: S608
                        f"DROP TABLE {table}",
                    ):
                        try:
                            await connection.execute(statement)
                        except asyncpg.InsufficientPrivilegeError:
                            continue
                        allowed.append(f"{role}: {statement}")
            finally:
                await connection.close()
        return allowed, partitions, len(await events_of(acme))

    allowed, partitions, events = asyncio.run(scenario())
    assert allowed == [f"{API}: SELECT id FROM audit.events"]  # noqa: S608
    assert len(partitions) == 121
    assert events == 1


def test_events_of_one_transaction_keep_their_order(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> list[audit.Event]:
        acme = await new_tenant(tenants, "acme")
        async with runtime(WORKER) as (work, _), work.transaction(acme) as connection:
            for number in range(20):
                await audit.record(connection, acme.tenant_id, ACTOR, "step.done", target=("step", str(number)))
        return [event for event in await events_of(acme) if event.action == "step.done"]

    events = asyncio.run(scenario())
    assert [event.target_id for event in events] == [str(number) for number in range(20)]
    assert len({event.occurred_at for event in events}) == 20, "the time orders them, not the random part of the id"


def test_an_event_cannot_name_another_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        async with runtime(WORKER) as (work, _), work.transaction(acme) as connection:
            await audit.record(connection, globex.tenant_id, ACTOR, "upload.requested", target=("upload", "1"))

    with pytest.raises(DBAPIError, match="row-level security"):
        asyncio.run(scenario())


def test_any_date_has_a_partition(migrated: str, connect: Connect) -> None:
    async def scenario() -> list[str]:
        admin = await connect(ADMIN, migrated)
        try:
            return [
                await admin.fetchval(
                    """
                    INSERT INTO audit.events (tenant_id, id, occurred_at, actor_type, actor_id, action, target_type,
                                              target_id)
                    VALUES (gen_random_uuid(), gen_random_uuid(), $1::text::timestamptz, 'system', 'w', 'a.b', 't', '1')
                    RETURNING tableoid::regclass::text
                    """,
                    at,
                )
                for at in (
                    "2020-01-01Z",
                    "2026-12-31 23:59:59Z",
                    "2027-01-01Z",
                    "2031-11-30Z",
                    "2031-12-01Z",
                    "2040-01-01Z",
                )
            ]
        finally:
            await admin.close()

    months = ("2026_12", "2026_12", "2027_01", "2031_11", "2031_12", "2036_12")
    assert asyncio.run(scenario()) == [f"audit.events_{month}" for month in months]


def test_the_whole_path_over_http_names_who_did_what(migrated: str, tenants: list[TenantContext], sd2: bytes) -> None:
    async def scenario(api: Api) -> tuple[list[dict[str, Any]], str, str]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, sd2)
        path, caller = f"/v1/uploads/{upload['id']}", api.caller(acme)
        mapping = await api.http.put(
            f"{path}/mappings/{SD2_MAPPING.dataset}",
            json=mapping_body(SD2_MAPPING),
            headers={**caller, "x-request-id": "request-4711", "user-agent": "browser/1"},
        )
        assert mapping.status_code == 200, mapping.text
        batch = await api.http.post(f"{path}:ingest", json={"dataset": SD2_MAPPING.dataset}, headers=caller)
        assert batch.status_code == 202, batch.text

        async def read() -> dict[str, Any]:
            return (await api.http.get(f"/v1/batches/{batch.json()['id']}", headers=caller)).json()  # type: ignore[no-any-return]

        await until(read, lambda found: found["status"] in ("committed", "quarantined", "failed"))
        listed = await api.http.get(EVENTS, headers=api.caller(acme, READER))
        assert listed.status_code == 200, listed.text
        return listed.json()["items"][::-1], upload["id"], batch.json()["id"]

    events, upload_id, batch_id = with_api(scenario)

    assert [(event["actor_type"], event["action"], event["target_id"]) for event in events[1:]] == [
        ("user", "upload.requested", upload_id),
        ("system", "upload.inspected", upload_id),
        ("user", "mapping.saved", events[3]["target_id"]),
        ("user", "batch.created", batch_id),
        ("system", "batch.staged", batch_id),
        ("system", "batch.validated", batch_id),
        ("system", "snapshot.created", events[-1]["target_id"]),
    ]
    saved = events[3]
    assert (saved["actor_id"], saved["request_id"], saved["user_agent"]) == ("user-1", "request-4711", "browser/1")
    assert saved["ip"] == "127.0.0.1" and len(saved["trace_id"]) == 32
    assert saved["details"] == {"dataset": SD2_MAPPING.dataset, "version": 1}
    assert upload_id in events[2]["actor_id"], "the system actor is the workflow"
    assert "vendas" not in str(events), "a file's name is the tenant's data"


def test_an_administrator_pages_and_filters_the_log_of_their_tenant(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        async with runtime(API) as (work, _):
            for number in range(5):
                async with work.transaction(acme) as connection:
                    await audit.record(
                        connection,
                        acme.tenant_id,
                        audit.Actor.user(f"user-{number % 2}"),
                        "upload.requested",
                        target=("upload", f"u{number}"),
                    )

        async def get(context: TenantContext = acme, roles: tuple[str, ...] = READER, **params: Any) -> Any:  # noqa: ANN401
            return await api.http.get(EVENTS, params=params, headers=api.caller(context, roles))

        seen, cursor = [], None
        while True:
            body = (await get(limit=2, **({} if cursor is None else {"cursor": cursor}))).json()
            assert len(body["items"]) <= 2
            seen += body["items"]
            if (cursor := body["next_cursor"]) is None:
                break
        targets = [event["target_id"] for event in seen]
        assert targets == ["u4", "u3", "u2", "u1", "u0", str(acme.tenant_id)]

        async def found(**params: Any) -> list[str]:  # noqa: ANN401
            return [event["target_id"] for event in (await get(**params)).json()["items"]]

        assert await found(action="tenant.created") == [str(acme.tenant_id)]
        assert await found(actor_id="user-1") == ["u3", "u1"]
        assert await found(target_id="u2") == ["u2"]
        at = {event["target_id"]: event["occurred_at"] for event in seen}
        assert await found(**{"from": at["u1"], "to": at["u3"]}) == ["u2", "u1"], "from is inclusive, to is not"

        first = (await get(limit=1)).json()["next_cursor"]
        assert (await get(limit=1, cursor=first, actor_id="user-1")).json()["code"] == "invalid_cursor"
        for wrong in (
            {"from": "2026-12-12T00:00:00"},  # no zone
            {"from": "0001-01-01T00:00:00+14:00"},  # before the first date PostgreSQL's driver can send
            {"to": "9999-12-31T23:59:59-14:00"},
            {"action": "upload"},
            {"actor_id": "a\x00"},  # a character PostgreSQL's text cannot hold
            {"target_id": "\x00"},
        ):
            assert (await get(**wrong)).status_code == 422, wrong
        assert [event["action"] for event in (await get(globex)).json()["items"]] == ["tenant.created"]
        assert (await get(globex, target_id="u2")).json()["items"] == []
        for role in ("planning-admin", "viewer", ""):
            assert (await get(roles=(role,))).status_code == 403, role
        assert (await api.http.get(EVENTS)).status_code == 401

    with_api(scenario)


def test_pages_come_from_an_index(migrated: str, connect: Connect) -> None:
    async def scenario() -> dict[str, str]:
        admin = await connect(ADMIN, migrated)
        try:
            await admin.execute(
                """
                INSERT INTO audit.events (tenant_id, id, occurred_at, actor_type, actor_id, action, target_type,
                                          target_id)
                SELECT CASE WHEN n % 2 = 0 THEN '00000000-0000-7000-8000-000000000001'::uuid
                            ELSE '00000000-0000-7000-8000-000000000002'::uuid END,
                       gen_random_uuid(), '2026-12-01Z'::timestamptz + n * interval '2 minutes',
                       'user', 'u' || n % 500,
                       CASE WHEN n % 20000 = 0 THEN 'mapping.saved' ELSE 'upload.requested' END, 'upload', n::text
                FROM generate_series(1, 100000) n
                """
            )
            await admin.execute("ANALYZE audit.events")
            tenant = "tenant_id = '00000000-0000-7000-8000-000000000001'"
            return {
                where: "\n".join(
                    row[0]
                    for row in await admin.fetch(
                        f"EXPLAIN (ANALYZE, TIMING OFF) SELECT * FROM audit.events WHERE {tenant} {where}"  # noqa: S608
                        " ORDER BY occurred_at DESC, id DESC LIMIT 101"
                    )
                )
                for where in ("", "AND actor_id = 'u10'", "AND target_id = '5000'", "AND action = 'mapping.saved'")
            }
        finally:
            await admin.close()

    for where, plan in asyncio.run(scenario()).items():
        # An empty month may be read in sequence: it costs nothing. The filled ones come from an index.
        assert not re.search(r"Seq Scan on events_(2026_12|2027_0[1-4])", plan), f"{where}\n{plan}"
        assert "Rows Removed by Filter" not in plan, f"{where}\n{plan}"
