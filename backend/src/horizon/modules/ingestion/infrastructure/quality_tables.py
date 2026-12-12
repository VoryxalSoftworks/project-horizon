"""The data quality tables (migration 20261212_0400_data_quality) and their reads and writes, each inside a
tenant transaction: RLS keeps every call to the bound tenant's rows."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, Column, Date, DateTime, Integer, Table, Uuid, insert, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import Grain
from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.ingestion.domain.quality import Finding, QualityReport, SeriesCounts, Severity, Totals
from horizon.modules.ingestion.infrastructure.tables import metadata

dq_reports = Table(
    "dq_reports",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("batch_id", Uuid, primary_key=True),
    Column("grain", JSONB(none_as_null=True)),
    Column("rows", BigInteger, nullable=False),
    Column("findings", JSONB, nullable=False),
    Column("totals", JSONB(none_as_null=True)),
    Column("series_listed", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

dq_series = Table(
    "dq_series",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("batch_id", Uuid, primary_key=True),
    Column("rank", Integer, primary_key=True),
    Column("keys", JSONB, nullable=False),
    Column("first_period", Date, nullable=False),
    Column("last_period", Date, nullable=False),
    Column("periods", Integer, nullable=False),
    Column("observed", Integer, nullable=False),
    Column("zeros", Integer, nullable=False),
    Column("censored", Integer, nullable=False),
    Column("missing", Integer, nullable=False),
    Column("longest_gap", Integer, nullable=False),
)

_COUNTS = [column for column in dq_series.c if column.name not in ("tenant_id", "batch_id", "rank")]
_INSERT_ROWS = 5_000  # per statement batch


@dataclass(frozen=True, slots=True)
class StoredReport:
    grain: Mapping[str, object] | None
    rows: int
    findings: tuple[Finding, ...]
    totals: Totals | None
    series_listed: int
    created_at: datetime


async def insert_report(
    conn: AsyncConnection, tenant_id: UUID, batch_id: UUID, grain: Grain | None, report: QualityReport
) -> None:
    await conn.execute(
        insert(dq_reports).values(
            tenant_id=tenant_id,
            batch_id=batch_id,
            grain=None if grain is None else {"keys": sorted(grain.keys), "bucket": grain.bucket},
            rows=report.rows,
            findings=[finding.as_dict() for finding in report.findings],
            totals=None if report.totals is None else asdict(report.totals),
            series_listed=len(report.series),
        )
    )
    for start in range(0, len(report.series), _INSERT_ROWS):
        await conn.execute(
            insert(dq_series),
            [
                {
                    "tenant_id": tenant_id,
                    "batch_id": batch_id,
                    "rank": rank,
                    "keys": dict(series.keys),
                    "first_period": series.first_period,
                    "last_period": series.last_period,
                    "periods": series.periods,
                    "observed": series.observed,
                    "zeros": series.zeros,
                    "censored": series.censored,
                    "missing": series.missing,
                    "longest_gap": series.longest_gap,
                }
                for rank, series in enumerate(report.series[start : start + _INSERT_ROWS], start=start + 1)
            ],
        )


async def read_report(conn: AsyncConnection, batch_id: UUID) -> StoredReport | None:
    row = (await conn.execute(select(dq_reports).where(dq_reports.c.batch_id == batch_id))).mappings().first()
    if row is None:
        return None
    return StoredReport(
        grain=row["grain"],
        rows=row["rows"],
        findings=tuple(
            Finding(f["rule"], Severity(f["severity"]), f["column"], f["count"], tuple(f["first_rows"]))
            for f in row["findings"]
        ),
        totals=None if row["totals"] is None else Totals(**row["totals"]),
        series_listed=row["series_listed"],
        created_at=row["created_at"],
    )


async def read_series(conn: AsyncConnection, batch_id: UUID, page: PageParams) -> tuple[list[SeriesCounts], str | None]:
    rows, cursor = await paginate(
        conn,
        select(dq_series.c.rank, *_COUNTS).where(dq_series.c.batch_id == batch_id),
        [dq_series.c.rank],
        page,
        query_id=query_digest("dq-report-series", str(batch_id), "rank"),
    )
    return [SeriesCounts(**{column.name: row._mapping[column] for column in _COUNTS}) for row in rows], cursor
