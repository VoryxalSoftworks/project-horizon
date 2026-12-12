"""Data quality reports end to end (issue #17), on a migrated throwaway database and the local stack: from an
upload over HTTP to its report, the counts per series against the synthetic dataset's answer key, isolation
between tenants, and a check that is repeated or runs twice at once.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from test_ingestion import ACTOR, SD2_MAPPING, RecordingStarter, new_tenant, runtime
from test_ingestion import uploaded as uploaded_file
from test_upload_routes import VIEWER, Api, ingested, mapping_body, uploaded, with_api

from horizon.core.canonical.contracts import CONTRACTS, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.core.db_roles import API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.lake import TenantLake
from horizon.core.tenancy import TenantContext
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application.processing import stage_batch
from horizon.modules.ingestion.application.quality import validate_batch
from horizon.modules.ingestion.domain.quality import assess
from horizon.modules.ingestion.domain.uploads import MAX_ROWS
from horizon.modules.ingestion.infrastructure import tables
from horizon.synthetic import resolve, write_dataset

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

KEYS = ("item_code", "location_code", "customer_code", "channel_code")
CANONICAL = ingestion.ColumnMapping(
    dataset="demand_history",
    columns={name: name for name in ("period_start", *KEYS, "demand_type", "quantity", "value", "observation_state")},
    grain=Grain(frozenset({*KEYS, "demand_type"}), "week"),
)
SMALL = ingestion.ColumnMapping(
    dataset="demand_history",
    columns={"item_code": "sku", "period_start": "week", "quantity": "qty"},
    constants={"observation_state": "observed"},
    grain=Grain(frozenset({"item_code"}), "week"),
)


async def report_of(api: Api, context: TenantContext, body: bytes, mapping: ingestion.ColumnMapping) -> dict[str, Any]:
    upload = await uploaded(api, context, body)
    batch = await ingested(api, context, upload["id"], mapping)
    response = await api.http.get(f"/v1/batches/{batch['id']}/dq-report", headers=api.caller(context, VIEWER))
    assert response.status_code == 200, response.text
    report: dict[str, Any] = response.json()
    assert report["status"] == batch["status"]
    return report


async def every_series(api: Api, context: TenantContext, batch_id: str, limit: int) -> list[dict[str, Any]]:
    series: list[dict[str, Any]] = []
    params: dict[str, str | int] = {"limit": limit}
    while True:
        path = f"/v1/batches/{batch_id}/dq-report/series"
        page = (await api.http.get(path, params=params, headers=api.caller(context, VIEWER))).json()
        series += page["items"]
        if page["next_cursor"] is None:
            return series
        params["cursor"] = page["next_cursor"]


def test_the_report_matches_the_synthetic_answer_key(
    migrated: str, tenants: list[TenantContext], tmp_path: Path
) -> None:
    write_dataset(resolve("tiny"), tmp_path)
    body = (tmp_path / "canonical/demand_history.csv").read_bytes()
    truth: dict[tuple[str, ...], list[tuple[date, str]]] = defaultdict(list)
    for line in pq.read_table(tmp_path / "truth/truth.parquet").sort_by("period_start").to_pylist():
        truth[tuple(line[key] for key in KEYS)].append((line["period_start"], line["truth_state"]))

    async def scenario(api: Api) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        acme = await new_tenant(tenants, "acme")
        report = await report_of(api, acme, body, CANONICAL)
        return report, await every_series(api, acme, report["batch_id"], limit=37)

    report, series = with_api(scenario)

    recorded = ("observed", "recorded_zero", "censored")
    expected = {}
    for key, line in truth.items():
        rows = [n for n, (_, state) in enumerate(line) if state in recorded]
        states = [state for _, state in line[rows[0] : rows[-1] + 1]]
        zeros, censored = states.count("recorded_zero"), states.count("censored")
        known = sum(state in recorded for state in states)
        expected[key] = (len(states), known - censored, zeros, censored, len(states) - known)
    names = ("periods", "observed", "zeros", "censored", "missing")
    assert {tuple(s["keys"][k] for k in KEYS): tuple(s[n] for n in names) for s in series} == expected
    assert report["status"] == "validated" and report["series_listed"] == len(expected)
    assert tuple(report["totals"][name] for name in names) == tuple(map(sum, zip(*expected.values(), strict=True)))
    assert [(s["missing"], s["longest_gap"]) for s in series] == sorted(
        ((s["missing"], s["longest_gap"]) for s in series), reverse=True
    )
    assert report["totals"]["missing"] > 0  # the dataset has gaps, so the comparison is not of nothing


def test_a_gap_validates_and_a_duplicate_quarantines(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> list[dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        gap = b"sku,week,qty\nA,2026-01-05,3\nA,2026-01-19,-1\n"
        duplicate = b"sku,week,qty\nA,2026-01-05,3\nA,2026-01-05,3\n"
        return [await report_of(api, acme, body, SMALL) for body in (gap, duplicate)]

    gap, duplicate = with_api(scenario)

    assert gap["status"] == "validated"
    assert [(f["rule"], f["severity"], f["count"]) for f in gap["findings"]] == [
        ("negative_quantity", "info", 1),
        ("gaps", "warning", 1),
    ]
    assert gap["grain"] == {"keys": ["item_code"], "bucket": "week"}
    assert duplicate["status"] == "quarantined" and duplicate["totals"] is None
    assert duplicate["findings"] == [
        {"rule": "duplicate_at_grain", "severity": "blocking", "column": None, "count": 1, "first_rows": [1]}
    ]


def test_codes_reach_only_the_series_of_their_own_tenant_and_no_log(
    migrated: str, tenants: list[TenantContext], caplog: pytest.LogCaptureFixture
) -> None:
    body = b"sku,week,qty\nSENTINEL-SKU,2026-01-05,3\nSENTINEL-SKU,2026-01-19,3\n"

    async def scenario(api: Api) -> tuple[dict[str, Any], list[dict[str, Any]], list[httpx.Response], httpx.Response]:
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        report = await report_of(api, acme, body, SMALL)
        path = f"/v1/batches/{report['batch_id']}/dq-report"
        them = [await api.http.get(p, headers=api.caller(other)) for p in (path, f"{path}/series")]
        roleless = await api.http.get(f"{path}/series", headers=api.caller(acme, ()))
        return report, await every_series(api, acme, report["batch_id"], limit=10), them, roleless

    with caplog.at_level(logging.DEBUG):
        report, series, them, roleless = with_api(scenario)

    assert "SENTINEL" not in json.dumps(report) and "SENTINEL" not in caplog.text
    assert [s["keys"] for s in series] == [{"item_code": "SENTINEL-SKU"}]
    assert [(r.status_code, r.json()["code"]) for r in them] == [(404, "batch_not_found")] * 2
    assert roleless.status_code == 403


def test_a_batch_that_failed_has_no_report(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> list[httpx.Response]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, b"sku,week,qty\nA,2026-01-05,three\n")
        batch = await ingested(api, acme, upload["id"], SMALL)
        assert batch["status"] == "failed"
        path = f"/v1/batches/{batch['id']}/dq-report"
        return [await api.http.get(p, headers=api.caller(acme)) for p in (path, f"{path}/series")]

    assert [(r.status_code, r.json()["code"]) for r in with_api(scenario)] == [(404, "dq_report_not_found")] * 2


def test_a_mapping_returns_the_grain_it_was_saved_with(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> list[httpx.Response]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, sd2)
        path = f"/v1/uploads/{upload['id']}/mappings/demand_history"
        saved = await api.http.put(path, json=mapping_body(SD2_MAPPING), headers=api.caller(acme))
        return [saved, await api.http.get(path, headers=api.caller(acme))]

    for response in with_api(scenario):
        assert response.json()["grain"] == {"keys": sorted(KEYS), "bucket": "week"}


async def staged(context: TenantContext, body: bytes, mapping: ingestion.ColumnMapping) -> ingestion.Batch:
    """A batch whose table is in `raw/` and that no workflow checks."""
    upload = await uploaded_file(context, body)
    async with runtime(API) as (work, _):
        await ingestion.save_mapping(work, context, upload.id, mapping, actor=ACTOR)
        batch = await ingestion.start_ingestion(
            work, RecordingStarter(), context, upload.id, dataset=mapping.dataset, actor=ACTOR
        )
    async with runtime(WORKER) as (work, storage):
        batch = await stage_batch(work, storage, context, batch.id, actor=ACTOR)
    assert batch.status is ingestion.BatchStatus.STAGED and batch.finished_at is None
    return batch


def test_checking_a_batch_again_or_twice_at_once_writes_one_report(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario() -> tuple[list[ingestion.Batch], ingestion.StoredReport, ingestion.StoredReport, int]:
        acme = await new_tenant(tenants, "acme")
        batch = await staged(acme, sd2, SD2_MAPPING)
        async with runtime(WORKER) as (work, storage):
            checked = await asyncio.gather(
                *(validate_batch(work, storage, acme, batch.id, actor=ACTOR) for _ in range(3))
            )
            _, first = await ingestion.get_report(work, acme, batch.id)
            checked.append(await validate_batch(work, storage, acme, batch.id, actor=ACTOR))
            _, again = await ingestion.get_report(work, acme, batch.id)
            async with work.transaction(acme) as conn:
                count = (await conn.exec_driver_sql("SELECT count(*) FROM ingestion.dq_series")).scalar_one()
        return checked, first, again, count

    checked, first, again, count = asyncio.run(scenario())

    assert len({(batch.status, batch.finished_at) for batch in checked}) == 1
    assert first == again and count == first.series_listed


def test_a_report_that_cannot_be_stored_leaves_the_batch_staged(
    migrated: str, sd2: bytes, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verdict and the report are one transaction: never a validated batch without its report."""

    async def broken(*_: object) -> None:
        raise ConnectionError

    async def scenario() -> tuple[ingestion.Batch, ingestion.Batch]:
        acme = await new_tenant(tenants, "acme")
        batch = await staged(acme, sd2, SD2_MAPPING)
        async with runtime(WORKER) as (work, storage):
            with monkeypatch.context() as patch:
                patch.setattr("horizon.modules.ingestion.infrastructure.quality_tables.insert_report", broken)
                with pytest.raises(ConnectionError):
                    await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
            return await ingestion.get_batch(work, acme, batch.id), await validate_batch(
                work, storage, acme, batch.id, actor=ACTOR
            )

    failed, retried = asyncio.run(scenario())

    assert failed.status is ingestion.BatchStatus.STAGED
    assert retried.status is ingestion.BatchStatus.VALIDATED


def test_a_batch_with_a_mapping_from_before_grains_is_quarantined(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario() -> tuple[ingestion.Batch, ingestion.StoredReport]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded_file(acme, sd2)
        async with runtime(API) as (work, _):
            saved = await ingestion.save_mapping(work, acme, upload.id, SD2_MAPPING, actor=ACTOR)
            async with work.transaction(acme) as conn:
                batch, _ = await tables.insert_batch(
                    conn,
                    acme.tenant_id,
                    upload_id=upload.id,
                    dataset="demand_history",
                    contract_version=1,
                    mapping_id=saved.id,
                    mapping_version=1,
                    mapping={key: value for key, value in SD2_MAPPING.as_dict().items() if key != "grain"},
                    ingest_date=date(2026, 12, 11),
                )
        async with runtime(WORKER) as (work, storage):
            await stage_batch(work, storage, acme, batch.id, actor=ACTOR)
            batch = await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
            return batch, (await ingestion.get_report(work, acme, batch.id))[1]

    batch, report = asyncio.run(scenario())

    assert batch.status is ingestion.BatchStatus.QUARANTINED
    assert [finding.rule for finding in report.findings] == ["grain_undeclared"] and report.grain is None


def test_no_other_tenant_reads_or_writes_a_report(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    async def scenario() -> tuple[dict[str, int], dict[str, int], list[str]]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        batch = await staged(acme, sd2, SD2_MAPPING)
        counts: list[dict[str, int]] = []
        refused: list[str] = []
        async with runtime(WORKER) as (work, storage):
            await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
            for context in (acme, globex):
                async with work.transaction(context) as conn:
                    counts.append(
                        {
                            table: (await conn.exec_driver_sql(f"SELECT count(*) FROM ingestion.{table}")).scalar_one()  # noqa: S608 - fixed names
                            for table in ("dq_reports", "dq_series")
                        }
                    )
            for statement in (
                "INSERT INTO ingestion.dq_reports (tenant_id, batch_id, rows, findings, series_listed) "  # noqa: S608
                f"VALUES ('{acme.tenant_id}', '{batch.id}', 0, '[]', 0)",
                "UPDATE ingestion.dq_reports SET rows = 0",
                "DELETE FROM ingestion.dq_series",
            ):
                try:
                    async with work.transaction(globex) as conn:
                        await conn.exec_driver_sql(statement)
                except Exception as error:
                    refused.append(type(error.__cause__.__cause__ or error).__name__)  # type: ignore[union-attr]
        return counts[0], counts[1], refused

    own, others, refused = asyncio.run(scenario())

    assert own["dq_reports"] == 1 and own["dq_series"] > 0
    assert others == {"dq_reports": 0, "dq_series": 0}
    assert refused == [asyncpg.InsufficientPrivilegeError.__name__] * 3


def test_the_largest_report_is_stored_and_paged(migrated: str, tenants: list[TenantContext]) -> None:
    """Two rows for each of 60,000 series: 50,000 are listed, and the totals cover all of them."""
    series = 60_000
    table = pa.table(
        {
            "period_start": pa.array([date(2026, 1, 5), date(2026, 1, 5) + timedelta(weeks=2)] * series, pa.date32()),
            "item_code": pa.array([f"SKU{n // 2}" for n in range(2 * series)]),
            "quantity": pa.array([1.0] * 2 * series),
            "observation_state": pa.array(["observed"] * 2 * series),
        }
    )
    schema = arrow_schema(CONTRACTS["demand_history"])
    table = pa.Table.from_arrays(
        [table.column(f.name) if f.name in table.column_names else pa.nulls(2 * series, f.type) for f in schema],
        schema=schema,
    )

    async def scenario() -> tuple[ingestion.StoredReport, list[ingestion.SeriesCounts], str | None]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded_file(acme, b"sku,week,qty\nA,2026-01-05,3\n")
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, upload.id, SMALL, actor=ACTOR)
            batch = await ingestion.start_ingestion(
                work, RecordingStarter(), acme, upload.id, dataset=SMALL.dataset, actor=ACTOR
            )
        async with runtime(WORKER) as (work, storage):
            lake = TenantLake(storage, acme)  # the table, as if staged from a large file
            await lake.write_table(lake.layout.raw(batch.dataset, batch.ingest_date, batch.id), table)
            await stage_batch(work, storage, acme, batch.id, actor=ACTOR)
            await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
        async with runtime(API) as (work, _):
            _, report = await ingestion.get_report(work, acme, batch.id)
            page, cursor = await ingestion.list_series(work, acme, batch.id, PageParams(1_000, None))
        return report, page, cursor

    report, page, cursor = asyncio.run(scenario())

    assert report.totals is not None
    assert (report.series_listed, report.totals.series, report.totals.missing) == (50_000, series, series)
    assert len(page) == 1_000 and cursor is not None


def test_the_largest_file_is_checked_in_bounded_time_and_memory(record_property: Callable[[str, object], None]) -> None:
    """MAX_ROWS rows, each its own series: the most groups, keys and gaps a file can have. Measured at about 2 s
    and 0.9 GB; the limits leave room for a busy runner and fail on a change of order, not on noise."""
    rows = MAX_ROWS
    codes = pa.array([f"SKU{n:07d}" for n in range(rows)])
    schema = arrow_schema(CONTRACTS["demand_history"])
    given = {
        "period_start": pa.array([date(2026, 1, 5)] * rows, pa.date32()),
        "item_code": codes,
        "quantity": pa.array([0.0] * rows),
        "observation_state": pa.array(["observed"] * rows),
    }
    table = pa.Table.from_arrays([given.get(f.name, pa.nulls(rows, f.type)) for f in schema], schema=schema)
    usual = pa.default_memory_pool()
    measured = pa.proxy_memory_pool(usual)
    pa.set_memory_pool(measured)
    try:
        started = time.perf_counter()
        report = assess(table, CONTRACTS["demand_history"], SMALL.grain, today=date(2026, 12, 11))
        seconds = time.perf_counter() - started
        peak = measured.max_memory()
    finally:
        pa.set_memory_pool(usual)
    record_property("seconds", round(seconds, 1))
    record_property("peak_mb", (peak or 0) >> 20)

    assert report.totals is not None and report.totals.zeros == rows and len(report.series) == 50_000
    assert seconds < 60 and peak is not None and peak < 1536 * 1024 * 1024
