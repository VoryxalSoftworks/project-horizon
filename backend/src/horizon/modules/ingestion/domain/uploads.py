"""Uploads and batches: what a tenant may send, and the states a file and its batch go through.

An upload is one file the tenant sends straight to the lake (`uploads/{upload_id}/source.<ext>`) with a
pre-signed URL. The worker inspects it (real size, file type from its bytes, checksum, header), and a
successful ingestion stages it as one batch of a canonical dataset in `raw/` and checks its quality. One
upload has at most one batch, so starting ingestion again changes nothing (02-data-platform §2).
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from horizon.modules.ingestion.domain.errors import InvalidParts, UnsupportedFile
from horizon.modules.ingestion.domain.window import Window

MAX_FILENAME = 255
MAX_ROWS = 2_000_000  # data rows of a CSV or XLSX file, which is parsed whole, and of any master data file
SNIFF_BYTES = 8192
# How long an upload URL works. Until it expires the file may still arrive, so a missing file is waited for;
# after it, the upload is rejected as not received.
UPLOAD_URL_TTL = timedelta(minutes=15)
# A Bridge Agent may send a large file in parts of this size (the last one is shorter), each with a URL of its own, and
# go on after a broken link for as long as RESUME_TTL. The store removes unfinished uploads after 7 days
# (infra/lake/retention.json), so a part is never gone while the upload can still be resumed.
PART_SIZE = 16 * 1024 * 1024
MAX_PARTS = 10_000  # the S3 API's limit
RESUME_TTL = timedelta(hours=72)


class FileFormat(StrEnum):
    CSV = "csv"
    XLSX = "xlsx"
    PARQUET = "parquet"


CONTENT_TYPES = {
    "text/csv": FileFormat.CSV,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": FileFormat.XLSX,
    "application/vnd.apache.parquet": FileFormat.PARQUET,
}
CONTENT_TYPE_OF = {fmt: content_type for content_type, fmt in CONTENT_TYPES.items()}


class UploadStatus(StrEnum):
    AWAITING_FILE = "awaiting_file"  # URL issued; the file may not have arrived
    INSPECTED = "inspected"  # the file is there, of its declared type, with a usable header
    REJECTED = "rejected"  # see `rejection`


class Run(StrEnum):
    """What asking for an attempt's workflow found. Each attempt has its own workflow id, which runs once."""

    STARTED = "started"  # this call started it
    RUNNING = "running"
    COMPLETED = "completed"  # it ended normally: its result is in the row, or the row waits on purpose
    ENDED = "ended"  # it failed, timed out or was stopped without recording a result: a next attempt may resume


def attempt_key(entity_id: object, attempt: int) -> str:
    """The workflow key of an attempt: the first keeps the entity's id alone, so ids already used stay valid."""
    if attempt < 1:
        raise ValueError("attempts start at 1")
    return str(entity_id) if attempt == 1 else f"{entity_id}.r{attempt}"


class BatchStatus(StrEnum):
    STAGING = "staging"
    STAGED = "staged"  # the canonical table is in raw/; its data quality is being checked
    VALIDATED = "validated"  # no blocking finding; warnings are in the report. Most datasets go on to `committed`
    COMMITTED = "committed"  # its rows are in a snapshot, or in the catalog
    QUARANTINED = "quarantined"  # a blocking finding; the tenant fixes the file or the mapping and uploads again
    FAILED = "failed"  # see `problems`; the tenant fixes the file and uploads it again


class Rejection(StrEnum):
    """Why an upload was rejected. Stable codes, shown to the tenant; never a value from the file."""

    NOT_RECEIVED = "not_received"
    SIZE_MISMATCH = "size_mismatch"
    TYPE_MISMATCH = "type_mismatch"
    UNREADABLE = "unreadable"
    EMPTY = "empty"  # a header and no data rows
    INVALID_HEADER = "invalid_header"
    TOO_MANY_ROWS = "too_many_rows"
    ENCRYPTED = "encrypted"
    UNSUPPORTED_COLUMNS = "unsupported_columns"  # nested, or too many
    LIMITS_EXCEEDED = "limits_exceeded"  # reading it takes more memory or time than a file may use
    CHANGED = "changed"  # the stored file is no longer the one inspected


def format_of(content_type: str) -> FileFormat:
    try:
        return CONTENT_TYPES[content_type]
    except KeyError:
        raise UnsupportedFile("uploads accept CSV (text/csv), XLSX and Parquet files only") from None


def stored_name(fmt: FileFormat) -> str:
    """The object's name in the lake. Never the tenant's file name, which is kept as data only."""
    return f"source.{fmt.value}"


def check_upload(filename: str, size: int, max_bytes: int) -> str:
    """The file name to record, after checking it and the declared size."""
    name = filename.strip()
    if not name or len(name) > MAX_FILENAME or any(unicodedata.category(ch).startswith("C") for ch in name):
        raise UnsupportedFile(f"a file name is 1 to {MAX_FILENAME} printable characters")
    if size <= 0:
        raise UnsupportedFile("the file is empty")
    if size > max_bytes:
        raise UnsupportedFile(f"files are limited to {max_bytes // (1024 * 1024)} MB")
    return name


def part_count(size: int, part_size: int) -> int:
    return -(-size // part_size)


def part_length(size: int, part_size: int, number: int) -> int:
    """The bytes of part `number` (from 1) of a file of `size` bytes. Raises `InvalidParts` when it has no such part."""
    count = part_count(size, part_size)
    if not 1 <= number <= count:
        raise InvalidParts(f"the file has parts 1 to {count}")
    return min(part_size, size - (number - 1) * part_size)


def sniff(head: bytes) -> FileFormat | None:
    """The file's type from its first bytes, whatever its name or declared type: XLSX is a ZIP package;
    Parquet starts with its magic bytes and has NUL bytes, which a CSV whose first column is named `PAR1` has not;
    CSV is text without NUL bytes. None for anything else."""
    if head.startswith(b"PK\x03\x04"):
        return FileFormat.XLSX
    if head.startswith((b"PAR1", b"PARE")) and b"\x00" in head:  # PARE: its footer is encrypted
        return FileFormat.PARQUET
    if not head or b"\x00" in head:
        return None
    for encoding in ("utf-8", "cp1252"):
        try:
            head.decode(encoding)
        except UnicodeDecodeError as error:
            if encoding == "utf-8" and error.start >= len(head) - 3:  # a character cut at the sniff boundary
                return FileFormat.CSV
            continue
        return FileFormat.CSV
    return None


@dataclass(frozen=True, slots=True)
class UploadBatch:
    """The batch an upload was ingested as: how to find it again."""

    id: UUID
    dataset: str
    status: BatchStatus


@dataclass(frozen=True, slots=True)
class Upload:
    id: UUID
    filename: str
    file_format: FileFormat
    size: int
    key: str
    status: UploadStatus
    sha256: str | None
    header: tuple[str, ...] | None
    header_signature: str | None
    rejection: Rejection | None
    created_at: datetime
    run_attempt: int = 1  # the attempt of its inspect workflow (each attempt has its own workflow id)
    batch: UploadBatch | None = None  # None until it is ingested
    part_size: int | None = None  # set when the file arrives in parts
    multipart_id: str | None = None  # the store's id of the unfinished upload, from the first part on
    url_expires_at: datetime | None = None  # when the URL of the last part ends

    def open(self, now: datetime) -> bool:
        """Whether a file may still arrive with a URL that was handed out: it then counts against the tenant's quota."""
        until = self.url_expires_at or self.created_at + UPLOAD_URL_TTL
        return self.status is UploadStatus.AWAITING_FILE and now < until


@dataclass(frozen=True, slots=True)
class BatchSource:
    """The approved version of a source mapping that a Bridge Agent ran for a batch (#507), and the periods it read.
    The batch of a fact dataset replaces that whole window, whatever rows are left in it. Master data has none."""

    mapping_id: UUID
    version: int
    window: Window | None


@dataclass(frozen=True, slots=True)
class Batch:
    id: UUID
    upload_id: UUID
    dataset: str
    contract_version: int
    mapping_id: UUID
    mapping_version: int
    status: BatchStatus
    ingest_date: date
    raw_prefix: str | None  # set from `staged` on; a batch the catalog refuses keeps it when it fails
    rows: int | None
    problems: tuple[dict[str, object], ...]
    created_at: datetime
    finished_at: datetime | None
    snapshot_id: UUID | None  # the snapshot this batch made; master data makes none
    # A validated hierarchy batch: the hierarchy datasets that have no validated batch yet, so the three
    # cannot load together. Filled when the batch is read for the tenant; empty otherwise.
    waiting_for: tuple[str, ...] = ()
    run_attempt: int = 1  # the attempt of its stage workflow (each attempt has its own workflow id)
    source: BatchSource | None = None  # None for a file that someone sent

    @property
    def window(self) -> Window | None:
        """The periods the batch declares that it covers; None when its rows say it."""
        return None if self.source is None else self.source.window
