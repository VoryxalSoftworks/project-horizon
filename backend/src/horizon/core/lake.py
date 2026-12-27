"""The lake: Parquet files under one prefix per tenant on any S3-API store (02-data-platform §3).

Every key is built here, from a `TenantContext`, and starts with `tenant={id}/`. No function takes a raw
tenant id or a free-form key, so code that holds one tenant's context cannot name another tenant's objects.
The store's policies add the second wall: each runtime reaches only the prefixes it needs (08 §4.3).

Each object carries the tag `horizon-class` with its data class. Lifecycle rules filter on it
(infra/lake/retention.json), because a prefix rule cannot match `tenant=*/raw/` across tenants.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
from collections.abc import AsyncGenerator, AsyncIterator, Collection, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from pathlib import Path
from typing import IO
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq
from opentelemetry import trace

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.canonical.validation import arrow_schema
from horizon.core.errors import HorizonError
from horizon.core.lake_files import LakeFile
from horizon.core.platform.object_storage import ListingPage, ObjectStorage, PresignedGet, PresignedPart, PresignedPut
from horizon.core.tenancy import TenantContext

CLASS_TAG = "horizon-class"
PART_ROWS = 1_000_000  # rows per Parquet file; writers and `read_parts` readers hold about two at a time
MANIFEST = "_manifest.json"
_tracer = trace.get_tracer(__name__)
ROW_GROUP_ROWS = 131_072  # rows per row group: readers can skip groups by their statistics
PARQUET = "application/vnd.apache.parquet"
_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_PREFIX = re.compile(r"tenant=[0-9a-f-]{36}/([a-z_]+)/(?:[^/]+/)*")


class DataClass(StrEnum):
    """The top-level prefixes under a tenant, and the value of the `horizon-class` tag."""

    UPLOADS = "uploads"  # files as the tenant sent them; the parsing worker turns them into raw
    RAW = "raw"
    CURATED = "curated"
    FEATURES = "features"
    OUTPUTS = "outputs"
    EXPORTS = "exports"


class InvalidLakePath(HorizonError):
    """A lake key would leave its prefix or name something that is not a canonical dataset."""

    code = "invalid_lake_path"
    status = 500
    title = "Invalid lake path"


@dataclass(frozen=True, slots=True)
class LakePrefix:
    """A directory of the lake: its key (ending in `/`), its data class and, for datasets, the contract."""

    key: str
    data_class: DataClass
    dataset: str | None = None

    def __post_init__(self) -> None:
        # The tag decides retention: a prefix whose class disagrees with its key would expire the wrong data.
        match = _PREFIX.fullmatch(self.key)
        if match is None or match.group(1) != self.data_class.value or ".." in self.key.split("/"):
            raise InvalidLakePath("a lake prefix is tenant={id}/<its data class>/.../")


class LakeLayout:
    """The prefixes of one tenant's lake (02-data-platform §3)."""

    def __init__(self, context: TenantContext) -> None:
        self.root = f"tenant={context.tenant_id}/"

    def uploads(self, upload_id: UUID) -> LakePrefix:
        return self._prefix(DataClass.UPLOADS, str(upload_id))

    def raw(self, dataset: str, ingest_date: date, batch_id: UUID) -> LakePrefix:
        return self._prefix(
            DataClass.RAW, _dataset(dataset), f"ingest_date={ingest_date.isoformat()}", f"batch={batch_id}", of=dataset
        )

    def curated_dataset(self, dataset: str) -> LakePrefix:
        """Where every snapshot of `dataset` keeps its files, one prefix per snapshot (`curated`)."""
        return self._prefix(DataClass.CURATED, _dataset(dataset), of=dataset)

    def curated(self, dataset: str, snapshot_id: UUID) -> LakePrefix:
        return self._prefix(DataClass.CURATED, _dataset(dataset), f"snapshot={snapshot_id}", of=dataset)

    def features(self, config_id: UUID, snapshot_id: UUID) -> LakePrefix:
        return self._prefix(DataClass.FEATURES, str(config_id), f"snapshot={snapshot_id}")

    def forecast_run(self, run_id: UUID) -> LakePrefix:
        return self._prefix(DataClass.OUTPUTS, "forecast_runs", f"run={run_id}")

    def forecast_run_table(self, run_id: UUID, name: str) -> LakePrefix:
        return self._prefix(DataClass.OUTPUTS, "forecast_runs", f"run={run_id}", name)

    def exports(self, export_id: UUID) -> LakePrefix:
        return self._prefix(DataClass.EXPORTS, str(export_id))

    def _prefix(self, data_class: DataClass, *parts: str, of: str | None = None) -> LakePrefix:
        return LakePrefix(self.root + "/".join((data_class.value, *parts)) + "/", data_class, of)

    def contains(self, key: str) -> bool:
        return key.startswith(self.root) and ".." not in key.split("/")


async def tenant_page(storage: ObjectStorage, context: TenantContext, more: str | None) -> ListingPage:
    """A page of everything the tenant has in the lake (`ObjectStorage.page`). A page with a key of anyone else is
    refused whole: what lists here deletes or counts what it gets."""
    root = LakeLayout(context).root  # tenant=<id>/
    page = await storage.page(root, more)
    if not all(each.key.startswith(root) for each in page.objects):
        raise InvalidLakePath("the store listed an object outside the tenant's prefix: this page is not used")
    return page


def _dataset(name: str) -> str:
    if name not in CONTRACTS:
        raise InvalidLakePath("raw and curated hold canonical datasets only")
    return name


def file_key(prefix: LakePrefix, name: str) -> str:
    """The key of one file in a prefix. The name is one path segment: no `/`, no `..`."""
    if not _FILE_NAME.fullmatch(name) or ".." in name:
        raise InvalidLakePath("a file name is one segment of letters, digits, '.', '_' or '-'")
    return prefix.key + name


@dataclass(frozen=True, slots=True)
class TablePart:
    """One Parquet part of a finished table. `sha256` is `None` for parts written before checksums."""

    name: str
    rows: int
    sha256: str | None


@dataclass(frozen=True, slots=True)
class TableManifest:
    """What a finished table holds, as its manifest lists it."""

    rows: int
    parts: tuple[TablePart, ...]


class TenantLake:
    """Reads and writes one tenant's lake. Every key is checked to stay under the tenant's prefix.

    A table write ends with a manifest listing its parts, their row counts and SHA-256; readers read only what a
    manifest lists, so they never see a write in progress, a failed write or a stray file. A prefix with a manifest
    is final. One without is an unfinished write, and writing it again replaces it: a retried job (Temporal retries
    activities) writes the same part names over the same keys.

    Parquet encoding and decoding run in threads (pyarrow releases the GIL), so a large table never blocks the
    event loop, and the next part is encoded or downloaded while the current one moves: one part in flight on
    each side, so memory stays at about two parts.
    """

    def __init__(self, storage: ObjectStorage, context: TenantContext) -> None:
        self._storage = storage
        self.layout = LakeLayout(context)

    async def write_table(self, prefix: LakePrefix, table: pa.Table) -> list[str]:
        """Write `table` as Parquet parts of at most `PART_ROWS` rows, then the manifest; returns the part keys.

        A dataset prefix takes only a table in that dataset's canonical schema, contract name and version
        included, so a reader always knows what it reads.
        """
        self._check(prefix.key)
        _check_schema(prefix, table.schema)
        if await self._storage.exists(prefix.key + MANIFEST):
            raise InvalidLakePath("a finished lake table is never rewritten")
        tags = {CLASS_TAG: prefix.data_class.value}
        starts = list(range(0, max(table.num_rows, 1), PART_ROWS))
        parts: list[dict[str, object]] = []
        written = 0
        with _tracer.start_as_current_span("lake.write_table", attributes={"lake.data_class": tags[CLASS_TAG]}) as span:
            pending = asyncio.ensure_future(asyncio.to_thread(_encode, table, starts[0]))
            try:
                for number in range(len(starts)):
                    buffer, rows = await pending
                    if number + 1 < len(starts):
                        pending = asyncio.ensure_future(asyncio.to_thread(_encode, table, starts[number + 1]))
                    name = f"part-{number:05d}.parquet"
                    written += buffer.getbuffer().nbytes
                    sha256 = await asyncio.to_thread(_digest, buffer.getbuffer())
                    await self._storage.put(file_key(prefix, name), buffer, tags=tags, content_type=PARQUET)
                    parts.append({"name": name, "rows": rows, "sha256": sha256})
            finally:
                pending.cancel()
            await self._write_manifest(prefix, table.num_rows, parts)
            span.set_attributes({"lake.parts": len(parts), "lake.rows": table.num_rows, "lake.bytes": written})
        return [file_key(prefix, str(part["name"])) for part in parts]

    async def write_table_files(self, prefix: LakePrefix, files: Sequence[tuple[Path, int]]) -> None:
        """Make a finished table of Parquet files on disk, each with its number of rows, in this order: for a table
        too large to hold. The files must be in the dataset's canonical schema, as for `write_table`. One is in memory
        at a time."""
        self._check(prefix.key)
        if await self._storage.exists(prefix.key + MANIFEST):
            raise InvalidLakePath("a finished lake table is never rewritten")
        parts: list[dict[str, object]] = []
        for number, (path, rows) in enumerate(files):
            data = await asyncio.to_thread(path.read_bytes)
            _check_schema(prefix, await asyncio.to_thread(pq.read_schema, pa.BufferReader(data)))
            name = f"part-{number:05d}.parquet"
            tags = {CLASS_TAG: prefix.data_class.value}
            await self._storage.put(file_key(prefix, name), io.BytesIO(data), tags=tags, content_type=PARQUET)
            parts.append({"name": name, "rows": rows, "sha256": await asyncio.to_thread(_digest, memoryview(data))})
        await self._write_manifest(prefix, sum(rows for _, rows in files), parts)

    async def _write_manifest(self, prefix: LakePrefix, rows: int, parts: Sequence[dict[str, object]]) -> None:
        manifest: dict[str, object] = {"rows": rows, "parts": parts}
        if prefix.dataset is not None:
            manifest["contract"] = {"name": prefix.dataset, "version": CONTRACTS[prefix.dataset].version}
        body = io.BytesIO(json.dumps(manifest).encode())
        tags = {CLASS_TAG: prefix.data_class.value}
        await self._storage.put(prefix.key + MANIFEST, body, tags=tags, content_type="application/json")

    async def has_table(self, prefix: LakePrefix) -> bool:
        """Whether a finished table (one with its manifest) is under `prefix`: a retried job checks this
        instead of writing again."""
        self._check(prefix.key)
        return await self._storage.exists(prefix.key + MANIFEST)

    async def read_parts(self, prefix: LakePrefix) -> AsyncGenerator[pa.Table]:
        """The parts of the table under `prefix`, one at a time: memory holds about two parts, not the table.

        Raises `InvalidLakePath` when the prefix holds no finished table, or a part's checksum or row count differs
        from the manifest (a part replaced after the write).
        """
        manifest = await self.table_manifest(prefix)
        parts = [(file_key(prefix, part.name), part) for part in manifest.parts]
        if not parts:
            return
        # Not the current span: a generator suspends at each `yield`, in its consumer's context.
        span = _tracer.start_span("lake.read_table", attributes={"lake.data_class": prefix.data_class.value})
        pending = asyncio.ensure_future(self._storage.get(parts[0][0]))
        try:
            for number, (_, listed) in enumerate(parts):
                data = await pending
                if number + 1 < len(parts):
                    pending = asyncio.ensure_future(self._storage.get(parts[number + 1][0]))
                if listed.sha256 is not None and await asyncio.to_thread(_digest, data) != listed.sha256:
                    raise InvalidLakePath("a lake part does not match its manifest")
                part = await asyncio.to_thread(_decode, data)
                if part.num_rows != listed.rows:
                    raise InvalidLakePath("a lake part does not match its manifest")
                yield part
            span.set_attributes({"lake.parts": len(parts), "lake.rows": manifest.rows})
        finally:
            pending.cancel()
            span.end()

    async def table_manifest(self, prefix: LakePrefix) -> TableManifest:
        """The manifest of the finished table under `prefix`. Raises `InvalidLakePath` when there is none."""
        self._check(prefix.key)
        if not await self._storage.exists(prefix.key + MANIFEST):
            raise InvalidLakePath("no finished table under the prefix")
        listed = json.loads(bytes(await self._storage.get(prefix.key + MANIFEST)))
        parts = tuple(TablePart(str(p["name"]), int(p["rows"]), p.get("sha256")) for p in listed["parts"])
        return TableManifest(int(listed["rows"]), parts)

    async def verify_table(self, prefix: LakePrefix) -> TableManifest:
        """Re-read every part of the table under `prefix` and compare it with its checksum, without decoding it;
        returns the manifest. Raises `InvalidLakePath` for a missing table or part, a part without a checksum or
        one that differs: a job checks its outputs this way before it reports them complete."""
        manifest = await self.table_manifest(prefix)
        for part in manifest.parts:
            if part.sha256 is None:
                raise InvalidLakePath("a lake part has no checksum to verify")
            key = file_key(prefix, part.name)
            if not await self._storage.exists(key):
                raise InvalidLakePath("a lake part the manifest lists is missing")
            if await asyncio.to_thread(_digest, await self._storage.get(key)) != part.sha256:
                raise InvalidLakePath("a lake part does not match its manifest")
        return manifest

    async def read_part_bytes(
        self, prefix: LakePrefix, *, skip: Collection[str] = ()
    ) -> AsyncIterator[tuple[TablePart, memoryview]]:
        """The Parquet bytes of each part of the table under `prefix`, but those whose SHA-256 is in `skip`,
        checked against the manifest's checksum and never decoded: for sending a table on as it is (to ClickHouse,
        say). One part in memory at a time, and the next one downloading. Raises `InvalidLakePath` as
        `verify_table` does."""
        manifest = await self.table_manifest(prefix)
        wanted = [(file_key(prefix, part.name), part) for part in manifest.parts if part.sha256 not in skip]
        async for part, data in self._checked(wanted):
            yield part, data

    async def read_file_bytes(self, files: Sequence[LakeFile]) -> AsyncIterator[tuple[LakeFile, memoryview]]:
        """The bytes of each listed file, checked as `read_files` checks them, never decoded."""
        for file in files:
            self._check(file.key)
        pending: asyncio.Future[memoryview] | None = None
        try:
            for number, file in enumerate(files):
                data = await (pending if pending is not None else self._storage.get(file.key))
                pending = (
                    asyncio.ensure_future(self._storage.get(files[number + 1].key)) if number + 1 < len(files) else None
                )
                if data.nbytes != file.bytes or await asyncio.to_thread(_digest, data) != file.sha256:
                    raise InvalidLakePath("a lake file is not the one that was listed")
                yield file, data
        finally:
            if pending is not None:
                pending.cancel()

    async def _checked(self, parts: list[tuple[str, TablePart]]) -> AsyncIterator[tuple[TablePart, memoryview]]:
        pending: asyncio.Future[memoryview] | None = None
        try:
            for number, (key, part) in enumerate(parts):
                if part.sha256 is None:
                    raise InvalidLakePath("a lake part has no checksum to verify")
                data = await (pending if pending is not None else self._storage.get(key))
                pending = (
                    asyncio.ensure_future(self._storage.get(parts[number + 1][0])) if number + 1 < len(parts) else None
                )
                if await asyncio.to_thread(_digest, data) != part.sha256:
                    raise InvalidLakePath("a lake part does not match its manifest")
                yield part, data
        finally:
            if pending is not None:
                pending.cancel()

    async def read_table(self, prefix: LakePrefix) -> pa.Table:
        """The whole table under `prefix`; for tables that fit in memory. Large ones: `read_parts`."""
        return pa.concat_tables([part async for part in self.read_parts(prefix)])

    async def write_parts(self, prefix: LakePrefix, name: str, table: pa.Table) -> list[LakeFile]:
        """Write `table` as `{name}-00000.parquet`, `{name}-00001.parquet`, … of at most `PART_ROWS` rows each,
        without a manifest: the caller keeps the returned list, and the files count for nothing until it does.

        For tables made of files that several versions share (a demand snapshot). The caller never uses a prefix
        twice, so a late attempt cannot replace a file that a list names. An empty table writes nothing.
        """
        self._check(prefix.key)
        _check_schema(prefix, table.schema)
        written: list[LakeFile] = []
        for number, start in enumerate(range(0, table.num_rows, PART_ROWS)):
            buffer, rows = await asyncio.to_thread(_encode, table, start)
            file = LakeFile(
                key=file_key(prefix, f"{name}-{number:05d}.parquet"),
                rows=rows,
                bytes=buffer.getbuffer().nbytes,
                sha256=await asyncio.to_thread(_digest, buffer.getbuffer()),
            )
            tags = {CLASS_TAG: prefix.data_class.value}
            await self._storage.put(file.key, buffer, tags=tags, content_type=PARQUET)
            written.append(file)
        return written

    async def read_files(self, files: Sequence[LakeFile]) -> AsyncGenerator[pa.Table]:
        """The listed files, one at a time and in order. Raises `InvalidLakePath` for one that is not the file
        that was listed: the checksum is compared before anything is decoded."""
        for file in files:
            self._check(file.key)
        if not files:
            return
        pending = asyncio.ensure_future(self._storage.get(files[0].key))
        try:
            for number, file in enumerate(files):
                data = await pending
                if number + 1 < len(files):
                    pending = asyncio.ensure_future(self._storage.get(files[number + 1].key))
                if data.nbytes != file.bytes or await asyncio.to_thread(_digest, data) != file.sha256:
                    raise InvalidLakePath("a lake file is not the one that was listed")
                yield await asyncio.to_thread(_decode, data)
        finally:
            pending.cancel()

    async def write_file(self, prefix: LakePrefix, name: str, body: IO[bytes], content_type: str) -> str:
        """Store one file as it is (an upload, an export), streamed in parts; returns its key."""
        key = file_key(prefix, name)
        self._check(key)
        await self._storage.put(key, body, tags={CLASS_TAG: prefix.data_class.value}, content_type=content_type)
        return key

    def presign_upload(
        self, upload_id: UUID, name: str, *, content_type: str, size: int, expires: timedelta
    ) -> tuple[str, PresignedPut]:
        """A write-once URL for the tenant to send one file to `uploads/{upload_id}/{name}` directly, so the
        bytes never pass through the API. Returns the key and the URL; the store refuses any other key, size or
        content type, and a second write."""
        prefix = self.layout.uploads(upload_id)
        key = file_key(prefix, name)
        self._check(key)
        put = self._storage.presign_put(
            key,
            content_type=content_type,
            content_length=size,
            tags={CLASS_TAG: prefix.data_class.value},
            expires=expires,
        )
        return key, put

    def upload_key(self, upload_id: UUID, name: str) -> str:
        """Where the file of an upload goes, `uploads/{upload_id}/{name}`."""
        key = file_key(self.layout.uploads(upload_id), name)
        self._check(key)
        return key

    async def start_parts(self, upload_id: UUID, name: str, *, content_type: str) -> str:
        """Let the file of an upload arrive in parts. Returns the store's id of the unfinished upload."""
        return await self._storage.create_multipart(
            self.upload_key(upload_id, name), content_type=content_type, tags={CLASS_TAG: DataClass.UPLOADS.value}
        )

    def presign_part(
        self, upload_id: UUID, name: str, multipart_id: str, number: int, *, size: int, expires: timedelta
    ) -> PresignedPart:
        """A URL for the tenant to send one part, of exactly `size` bytes, directly to the store."""
        key = self.upload_key(upload_id, name)
        return self._storage.presign_part(key, multipart_id, number, content_length=size, expires=expires)

    async def join_parts(self, upload_id: UUID, name: str, multipart_id: str, etags: Sequence[str]) -> None:
        """Make the file of its parts, once. Errors as for `ObjectStorage.complete_multipart`."""
        await self._storage.complete_multipart(self.upload_key(upload_id, name), multipart_id, etags)

    async def drop_parts(self, upload_id: UUID, name: str, multipart_id: str) -> None:
        """Delete the parts of a file that will not be finished."""
        await self._storage.abort_multipart(self.upload_key(upload_id, name), multipart_id)

    def presign_download(self, export_id: UUID, name: str, *, expires: timedelta) -> PresignedGet:
        """A URL for the tenant to fetch `exports/{export_id}/{name}` directly, so the bytes never pass through the
        API. Only exports are signed for reading: everything else stays behind the API."""
        key = file_key(self.layout.exports(export_id), name)
        self._check(key)
        return self._storage.presign_get(key, filename=name, expires=expires)

    async def read_file(self, prefix: LakePrefix, name: str) -> bytes:
        key = file_key(prefix, name)
        self._check(key)
        return bytes(await self._storage.get(key))

    async def download_file(self, prefix: LakePrefix, name: str, path: Path) -> str:
        """Write one file to `path`, for one too large to hold, and return its SHA-256."""
        key = file_key(prefix, name)
        self._check(key)
        return await self._storage.download(key, path)

    async def list_keys(self, prefix: LakePrefix) -> list[str]:
        """Every key under `prefix`."""
        return await self._storage.list_keys(prefix.key)

    async def delete_keys(self, keys: Sequence[str], *, at_once: int = 8) -> None:
        """Delete these keys of the tenant's, a few at a time. Each key is checked to be the tenant's first. One
        that fails does not stop the others; the first failure is raised once all are tried."""
        for key in keys:
            self._check(key)
        gate = asyncio.Semaphore(at_once)

        async def one(key: str) -> None:
            async with gate:
                await self._storage.delete(key)

        failed = [
            outcome
            for outcome in await asyncio.gather(*(one(key) for key in keys), return_exceptions=True)
            if isinstance(outcome, BaseException)
        ]
        if failed:
            raise failed[0]

    def _check(self, key: str) -> None:
        if not self.layout.contains(key):  # unreachable through the layout; a guard against a future misuse
            raise InvalidLakePath("a lake key left its tenant's prefix")


def _check_schema(prefix: LakePrefix, schema: pa.Schema) -> None:
    if prefix.dataset is not None and not schema.equals(arrow_schema(CONTRACTS[prefix.dataset]), check_metadata=True):
        raise InvalidLakePath("the table is not in the canonical schema of the prefix's dataset")


def _digest(data: memoryview) -> str:
    return hashlib.sha256(data).hexdigest()


def _encode(table: pa.Table, start: int) -> tuple[io.BytesIO, int]:
    part = table.slice(start, PART_ROWS)
    buffer = io.BytesIO()
    pq.write_table(part, buffer, row_group_size=ROW_GROUP_ROWS, compression="zstd")
    buffer.seek(0)
    return buffer, part.num_rows


def _decode(data: memoryview) -> pa.Table:
    return pq.read_table(pa.BufferReader(pa.py_buffer(data)))
