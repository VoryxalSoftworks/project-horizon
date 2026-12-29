"""Exports of a forecast run (issue #151) and of a plan version (issue #314), what a planner downloads
to compare with their spreadsheet, and of a purchase release (issue #46), what an ERP imports.

Pure: no I/O. An export is made in the background from stored results and downloaded through a short
link (02-data-platform §7).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal
from uuid import UUID

from horizon.core.data_scope import DataScope
from horizon.modules.forecasting.domain.errors import ForecastingError

EXPORT_TTL = timedelta(days=7)  # the lake's lifecycle deletes `exports/` objects after 7 days (02-data-platform §6)
LINK_TTL = timedelta(seconds=60)  # a download link: long enough to start the download, too short to share
XLSX_ROWS = 1_048_576  # a worksheet's rows, the header included: 1,048,575 data rows
# A queued export older than this was lost (its workflow ended without finishing it): asking again makes another.
# At least the workflow's whole budget (workflows.export.EXPORT_BUDGET, a test checks it).
QUEUED_AT_MOST = timedelta(hours=3)
# Failures that asking again repeats: the failed export is returned, and no job starts.
LASTING_FAILURES = frozenset({"export_too_large"})


class ExportKind(StrEnum):
    FORECAST = "forecast"  # history used, point forecast and range, per series and period
    HOLDOUT = "holdout"  # error and bias by segment and lag range, against seasonal naive
    RELEASE = "release"  # a purchase release: what to buy, for the ERP
    PLAN = "plan"  # a plan version: the run's forecast and the plan's number, per series and period


type RunExportKind = Literal[ExportKind.FORECAST, ExportKind.HOLDOUT]  # what a run alone can give


class ExportFormat(StrEnum):
    CSV = "csv"
    XLSX = "xlsx"  # up to XLSX_ROWS rows, the header included
    PARQUET = "parquet"  # typed columns, for BI tools and data lakes; no row limit, as CSV


class ExportStatus(StrEnum):
    QUEUED = "queued"
    READY = "ready"
    FAILED = "failed"


CONTENT_TYPES = {
    ExportFormat.CSV: "text/csv",
    ExportFormat.XLSX: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ExportFormat.PARQUET: "application/vnd.apache.parquet",
}


class ExportNotFound(ForecastingError):
    code = "export_not_found"
    status = 404
    title = "Export not found"


class ExportNotReady(ForecastingError):
    """The export is still being made, or it failed: its status says which."""

    code = "export_not_ready"
    status = 409
    title = "Export not ready"


class ExportExpired(ForecastingError):
    code = "export_expired"
    status = 410
    title = "Export expired"


class ExportTooLarge(ForecastingError):
    """More rows than one worksheet holds. CSV and Parquet have no such limit."""

    code = "export_too_large"
    status = 422
    title = "Export too large for XLSX"


@dataclass(frozen=True, slots=True)
class ExportedPlan:
    version_id: UUID
    edits_seq: int  # the last of the version's edits that the file has; 0 for none


@dataclass(frozen=True, slots=True)
class ExportRecord:
    id: UUID
    run_id: UUID | None  # None for a `RELEASE` export
    kind: ExportKind
    format: ExportFormat
    status: ExportStatus
    rows: int | None
    bytes: int | None
    sha256: str | None
    error_code: str | None
    created_at: datetime
    finished_at: datetime | None
    expires_at: datetime
    plan: ExportedPlan | None = None  # of a `PLAN` export, whose `run_id` is the run the plan is built on
    release_id: UUID | None = None  # of a `RELEASE` export
    data_scope: DataScope | None = None  # of the member who asked, when they had one: the file has only that part

    @property
    def filename(self) -> str:
        """The file's name in the lake and in the download: the kind and the run, or the plan version and its last edit,
        which a planner recognises."""
        if self.plan is not None:
            part = "" if self.data_scope is None else "-part"
            return f"{self.kind.value}-{self.plan.version_id}-{self.plan.edits_seq}{part}.{self.format.value}"
        return f"{self.kind.value}-{self.release_id or self.run_id}.{self.format.value}"

    def expired(self, now: datetime) -> bool:
        return now >= self.expires_at

    def reusable(self, now: datetime) -> bool:
        """Asking again for the same run or plan, kind and format gets this one: it is made, being made (not lost), or
        failed in a way asking again repeats, and has a day left at least, so a link from it works for a while."""
        if now >= self.expires_at - timedelta(days=1):
            return False
        if self.status is ExportStatus.FAILED:
            return self.error_code in LASTING_FAILURES
        if self.status is ExportStatus.QUEUED:
            return now < self.created_at + QUEUED_AT_MOST
        return True
