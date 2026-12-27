"""Typed errors of the ingestion module. Raise them instead of returning error codes.

Messages name columns, rules and counts, never a value from the tenant's file: errors reach logs and workflow
histories, and a value can be personal or commercial data.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from horizon.core.errors import HorizonError


class IngestionError(HorizonError):
    """Base of every ingestion error; subclasses set a stable `code`."""

    code = "ingestion_error"
    status = 400
    title = "Ingestion request rejected"


class UnsupportedFile(IngestionError):
    """Not a file type, size or name that uploads accept."""

    code = "unsupported_file"
    status = 422
    title = "Unsupported file"


class InvalidHeader(IngestionError):
    """The file's first row is not a usable header: empty, duplicate or overlong column names."""

    code = "invalid_header"
    status = 422
    title = "Invalid header"


class InvalidMapping(IngestionError):
    """A column mapping that does not fit its dataset's contract or the file's header."""

    code = "invalid_mapping"
    status = 422
    title = "Invalid mapping"


class UploadNotFound(IngestionError):
    code = "upload_not_found"
    status = 404
    title = "Upload not found"


class UploadNotReady(IngestionError):
    """The upload is not inspected yet, or was rejected."""

    code = "upload_not_ready"
    status = 409
    title = "Upload not ready"


class UploadExpired(IngestionError):
    """The upload was asked for too long ago to be resumed. Ask for a new one and send the file from the start."""

    code = "upload_expired"
    status = 409
    title = "Upload expired"


class InvalidParts(IngestionError):
    """Not the parts of this upload: a number it does not have, or not the ones the store holds."""

    code = "invalid_parts"
    status = 422
    title = "Invalid parts"


class MappingNotFound(IngestionError):
    """No mapping with that id, or none saved for this dataset and header."""

    code = "mapping_not_found"
    status = 404
    title = "Mapping not found"


class BatchNotFound(IngestionError):
    code = "batch_not_found"
    status = 404
    title = "Batch not found"


class ReportNotFound(IngestionError):
    """The batch has no data quality report: it is not checked yet, or it failed before the check."""

    code = "dq_report_not_found"
    status = 404
    title = "Data quality report not found"


class SnapshotNotFound(IngestionError):
    code = "demand_snapshot_not_found"
    status = 404
    title = "Demand snapshot not found"


class InventorySnapshotNotFound(SnapshotNotFound):
    code = "inventory_snapshot_not_found"
    title = "Inventory snapshot not found"


class SnapshotNotProjected(IngestionError):
    """The snapshot's rows are not in the serving store: their load is running or failed, or the snapshot was
    replaced and its rows were deleted."""

    code = "snapshot_not_projected"
    status = 409
    title = "Demand snapshot not loaded"


class AlreadyIngested(IngestionError):
    """The upload already has a batch of another dataset or with another mapping: one upload, one batch."""

    code = "already_ingested"
    status = 409
    title = "Upload already ingested"


class FileNotYetReceived(Exception):  # noqa: N818 - a condition to wait for, not a failure
    """The upload's URL still works and the file is not there yet. Not an `IngestionError`: the inspection
    activity raises it so Temporal retries until the file arrives or the URL expires."""


@dataclass(frozen=True, slots=True)
class Problem:
    """Rows of one column that break one rule while mapping to the contract. Row numbers count data rows from
    0, after the header."""

    rule: str  # "type": the text is not a value of the column's type; "required": a required column is empty
    column: str
    rows: int
    first_rows: tuple[int, ...]  # up to 10

    def as_dict(self) -> dict[str, object]:
        return {"rule": self.rule, "column": self.column, "rows": self.rows, "first_rows": list(self.first_rows)}


class ConformFailed(IngestionError):
    """Rows that cannot be stored in the canonical schema. Carries counts and row numbers, never values."""

    code = "conform_failed"
    status = 422
    title = "File does not fit the dataset"

    def __init__(self, problems: Sequence[Problem]) -> None:
        self.problems = tuple(problems)
        super().__init__(self.summary())

    def summary(self) -> str:
        return "; ".join(f"{p.column}: {p.rows} row(s) {p.rule}" for p in self.problems)
