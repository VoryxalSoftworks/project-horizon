"""Parquet uploads end to end (issue #317), on a migrated throwaway database and the local stack: from the file of an
agent to its snapshot, the same report and snapshot as the same rows in CSV, whether the batch is worked on whole or in
pieces, and what a refused file leaves.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import random
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from agent_certs import TestCA
from test_data_quality import SMALL
from test_ingestion import ACTOR, CSV, RecordingStarter, new_tenant, runtime, uploaded
from test_ingestion_gateway import Gateway, agent_ca, enrolled, sent, until, with_gateway

from horizon.core.db_roles import API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.lake import PARQUET
from horizon.core.tenancy import TenantContext
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application import quality, snapshots
from horizon.modules.ingestion.application.processing import stage_batch
from horizon.modules.ingestion.application.quality import validate_batch
from horizon.modules.ingestion.application.snapshots import commit_batch
from horizon.modules.ingestion.infrastructure import parquet_reader, tables

__all__ = ["agent_ca"]  # a fixture
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Row = tuple[str, date, Decimal | None]


def weeks(seed: int, *, repeated: bool = False) -> list[Row]:
    """Weeks of a few items with gaps, in no order."""
    rng = random.Random(seed)  # noqa: S311 - test data
    rows: list[Row] = [
        (f"SKU{item}", date(2026, 1, 5) + timedelta(weeks=week), Decimal(rng.randrange(-100, 10_000)) / 100)
        for item in range(20)
        for week in rng.sample(range(40), 25)
    ]
    rng.shuffle(rows)
    return [*rows, rows[3], rows[7]] if repeated else rows


def as_csv(rows: list[Row]) -> bytes:
    lines = [f"{item},{week.isoformat()},{quantity}" for item, week, quantity in rows]
    return ("\n".join(["sku,week,qty", *lines]) + "\n").encode()


def as_parquet(rows: list[Row], **options: Any) -> bytes:  # noqa: ANN401
    items, days, quantities = zip(*rows, strict=True)
    table = pa.table({"sku": items, "week": pa.array(days), "qty": pa.array(quantities, pa.decimal128(12, 2))})
    buffer = io.BytesIO()
    pq.write_table(table, buffer, **({"row_group_size": 128} | options))
    return buffer.getvalue()


async def started(context: TenantContext, body: bytes, content_type: str) -> ingestion.Batch:
    upload = await uploaded(context, body, "extract", content_type)
    assert upload.header == ("sku", "week", "qty"), upload.rejection
    async with runtime(API) as (work, _):
        await ingestion.save_mapping(work, context, upload.id, SMALL, actor=ACTOR)
        return await ingestion.start_ingestion(
            work, RecordingStarter(), context, upload.id, dataset=SMALL.dataset, actor=ACTOR
        )


async def processed(
    context: TenantContext, body: bytes, content_type: str
) -> tuple[ingestion.Batch, ingestion.StoredReport, list[ingestion.SeriesCounts]]:
    batch = await started(context, body, content_type)
    async with runtime(WORKER) as (work, storage):
        for step in (stage_batch, validate_batch, commit_batch):
            batch = await step(work, storage, context, batch.id, actor=ACTOR)
    async with runtime(API) as (work, _):
        _, report = await ingestion.get_report(work, context, batch.id)
        series, _ = await ingestion.list_series(work, context, batch.id, PageParams(100, None))
    return batch, report, series


async def rows_of(context: TenantContext, batch: ingestion.Batch) -> list[dict[str, Any]]:
    assert batch.snapshot_id is not None
    async with runtime(WORKER) as (work, storage):
        snapshot = await ingestion.get_snapshot(work, context, batch.snapshot_id)
        parts = [part async for part in ingestion.read_snapshot(storage, context, snapshot)]
    return pa.concat_tables(parts).to_pylist()


@pytest.mark.parametrize("repeated", [False, True])
def test_the_same_rows_give_the_same_report_and_snapshot(
    repeated: bool, migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = weeks(1, repeated=repeated)

    async def scenario() -> list[tuple[Any, ...]]:
        found = []
        for slug, body, kind, in_pieces in (
            ("whole", as_csv(rows), CSV, False),
            ("typed", as_parquet(rows), PARQUET, False),
            ("pieces", as_parquet(rows), PARQUET, True),
        ):
            for module in (quality, snapshots):
                monkeypatch.setattr(module, "is_large", lambda _, large=in_pieces: large)
            monkeypatch.setattr(quality, "piece_count", lambda _: 8)
            context = await new_tenant(tenants, slug)
            batch, report, series = await processed(context, body, kind)
            snapshot = [] if repeated else await rows_of(context, batch)
            found.append((batch.status, batch.rows, report.findings, report.totals, series, snapshot))
        return found

    whole, typed, pieces = asyncio.run(scenario())

    assert whole == typed == pieces
    expected = ingestion.BatchStatus.QUARANTINED if repeated else ingestion.BatchStatus.COMMITTED
    assert whole[0] is expected and whole[1] == len(rows)
    assert repeated or len(whole[-1]) == len(rows)


def test_an_agent_sends_a_parquet_extract(migrated: str, tenants: list[TenantContext], agent_ca: TestCA) -> None:  # noqa: F811
    rows = weeks(2)

    async def scenario(gateway: Gateway) -> tuple[dict[str, Any], dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        certificate = await enrolled(agent_ca, acme)
        headers = gateway.as_agent(certificate)
        nested = pa.table({"sku": [["A"]]})
        buffer = io.BytesIO()
        pq.write_table(nested, buffer)
        refused = await sent(gateway, certificate, buffer.getvalue(), PARQUET)
        upload = await sent(gateway, certificate, as_parquet(rows), PARQUET)
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, uuid.UUID(upload["id"]), SMALL, actor=ACTOR)
        path = f"/agent/v1/uploads/{upload['id']}:ingest"
        batch = (await gateway.http.post(path, json={"dataset": SMALL.dataset}, headers=headers)).json()

        async def read() -> dict[str, Any]:
            return (await gateway.http.get(f"/agent/v1/batches/{batch['id']}", headers=headers)).json()  # type: ignore[no-any-return]

        return refused, await until(read, lambda b: b["status"] not in ("staging", "staged", "validated"))

    refused, batch = with_gateway(agent_ca, scenario)

    assert (refused["status"], refused["rejection"]) == ("rejected", "unsupported_columns")
    assert (batch["status"], batch["rows"], batch["problems"]) == ("committed", len(rows), 0)


def test_a_file_that_does_not_fit_leaves_its_problems_and_no_table(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = weeks(3)
    rows[300] = (rows[300][0], rows[300][1], None)

    async def scenario() -> tuple[ingestion.Batch, ingestion.Batch, ingestion.Upload]:
        acme = await new_tenant(tenants, "acme")
        items, days, _ = zip(*rows, strict=True)
        quantities = [float("nan") if quantity is None else float(quantity) for *_, quantity in rows]
        buffer = io.BytesIO()
        pq.write_table(pa.table({"sku": items, "week": pa.array(days), "qty": quantities}), buffer, row_group_size=100)
        first = await started(acme, buffer.getvalue(), PARQUET)
        slow = await started(acme, as_parquet(weeks(4)), PARQUET)
        async with runtime(WORKER) as (work, storage):
            failed = await stage_batch(work, storage, acme, first.id, actor=ACTOR)
            monkeypatch.setattr(parquet_reader, "STAGE_SECONDS", 0.01)
            stopped = await stage_batch(work, storage, acme, slow.id, actor=ACTOR)
        short = await uploaded(acme, b"PAR1\x00 not a Parquet file", "extract", PARQUET)
        return failed, stopped, short

    failed, stopped, short = asyncio.run(scenario())

    assert failed.status is ingestion.BatchStatus.FAILED and failed.raw_prefix is None
    assert failed.problems == ({"rule": "type", "column": "quantity", "rows": 1, "first_rows": [300]},)
    assert stopped.problems == ({"rule": "file", "reason": "limits_exceeded"},)
    assert short.rejection is ingestion.Rejection.UNREADABLE


def test_a_stage_that_stopped_after_writing_is_resumed(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> tuple[ingestion.Batch, int]:
        acme = await new_tenant(tenants, "acme")
        batch = await started(acme, as_parquet(weeks(5)), PARQUET)
        async with runtime(WORKER) as (work, storage):
            real = tables.mark_staged

            async def stops(*_: Any, **__: Any) -> bool:  # noqa: ANN401
                raise ConnectionError("the worker stopped")

            monkeypatch.setattr(tables, "mark_staged", stops)
            with pytest.raises(ConnectionError):
                await stage_batch(work, storage, acme, batch.id, actor=ACTOR)
            monkeypatch.setattr(tables, "mark_staged", real)
            again = await stage_batch(work, storage, acme, batch.id, actor=ACTOR)
        return again, len(weeks(5))

    batch, rows = asyncio.run(scenario())

    assert batch.status is ingestion.BatchStatus.STAGED and batch.rows == rows
