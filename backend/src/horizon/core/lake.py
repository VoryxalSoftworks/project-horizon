"""The lake: Parquet files under one prefix per tenant on any S3-API store (02-data-platform §3).

Every key is built here, from a `TenantContext`, and starts with `tenant={id}/`. No function takes a raw
tenant id or a free-form key, so code that holds one tenant's context cannot name another tenant's objects.
The store's policies add the second wall: each runtime reaches only the prefixes it needs (08 §4.3).

Each object carries the tag `horizon-class` with its data class. Lifecycle rules filter on it
(infra/lake/retention.json), because a prefix rule cannot match `tenant=*/raw/` across tenants.
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import IO
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.canonical.validation import arrow_schema
from horizon.core.errors import HorizonError
from horizon.core.platform.object_storage import ObjectNotFound, ObjectStorage
from horizon.core.tenancy import TenantContext

CLASS_TAG = "horizon-class"
PART_ROWS = 1_000_000  # rows per Parquet file: a writer, and a reader of `read_parts`, holds one part
MANIFEST = "_manifest.json"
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

    def curated(self, dataset: str, snapshot_id: UUID) -> LakePrefix:
        return self._prefix(DataClass.CURATED, _dataset(dataset), f"snapshot={snapshot_id}", of=dataset)

    def features(self, config_id: UUID, snapshot_id: UUID) -> LakePrefix:
        return self._prefix(DataClass.FEATURES, str(config_id), f"snapshot={snapshot_id}")

    def forecast_run(self, run_id: UUID) -> LakePrefix:
        return self._prefix(DataClass.OUTPUTS, "forecast_runs", f"run={run_id}")

    def exports(self, export_id: UUID) -> LakePrefix:
        return self._prefix(DataClass.EXPORTS, str(export_id))

    def _prefix(self, data_class: DataClass, *parts: str, of: str | None = None) -> LakePrefix:
        return LakePrefix(self.root + "/".join((data_class.value, *parts)) + "/", data_class, of)

    def contains(self, key: str) -> bool:
        return key.startswith(self.root) and ".." not in key.split("/")


def _dataset(name: str) -> str:
    if name not in CONTRACTS:
        raise InvalidLakePath("raw and curated hold canonical datasets only")
    return name


def file_key(prefix: LakePrefix, name: str) -> str:
    """The key of one file in a prefix. The name is one path segment: no `/`, no `..`."""
    if not _FILE_NAME.fullmatch(name) or ".." in name:
        raise InvalidLakePath("a file name is one segment of letters, digits, '.', '_' or '-'")
    return prefix.key + name


class TenantLake:
    """Reads and writes one tenant's lake. Every key is checked to stay under the tenant's prefix.

    Table prefixes are write-once (batch, snapshot and run ids are new each time), and a write ends with a
    manifest listing its parts. Readers read only what a manifest lists, so they never see a write in progress,
    a failed write or a stray file.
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
        if prefix.dataset is not None and not table.schema.equals(
            arrow_schema(CONTRACTS[prefix.dataset]), check_metadata=True
        ):
            raise InvalidLakePath("the table is not in the canonical schema of the prefix's dataset")
        if await self._storage.keys(prefix.key):
            raise InvalidLakePath("a lake table prefix is written once")
        keys = []
        for number, start in enumerate(range(0, max(table.num_rows, 1), PART_ROWS)):
            buffer = io.BytesIO()
            pq.write_table(table.slice(start, PART_ROWS), buffer, row_group_size=ROW_GROUP_ROWS, compression="zstd")
            buffer.seek(0)
            key = file_key(prefix, f"part-{number:05d}.parquet")
            await self._storage.put(key, buffer, tags={CLASS_TAG: prefix.data_class.value}, content_type=PARQUET)
            keys.append(key)
        manifest = {"parts": [key.removeprefix(prefix.key) for key in keys], "rows": table.num_rows}
        body = io.BytesIO(json.dumps(manifest).encode())
        await self._storage.put(
            prefix.key + MANIFEST, body, tags={CLASS_TAG: prefix.data_class.value}, content_type="application/json"
        )
        return keys

    async def read_parts(self, prefix: LakePrefix) -> AsyncIterator[pa.Table]:
        """The parts of the table under `prefix`, one at a time: memory holds one part, not the table."""
        self._check(prefix.key)
        try:
            manifest = json.loads(await self._storage.get(prefix.key + MANIFEST))
        except ObjectNotFound:
            raise InvalidLakePath("no complete table under the prefix") from None
        for name in manifest["parts"]:
            data = await self._storage.get(file_key(prefix, name))
            yield pq.read_table(pa.BufferReader(data))

    async def read_table(self, prefix: LakePrefix) -> pa.Table:
        """The whole table under `prefix`; for tables that fit in memory. Large ones: `read_parts`."""
        return pa.concat_tables([part async for part in self.read_parts(prefix)])

    async def write_file(self, prefix: LakePrefix, name: str, body: IO[bytes], content_type: str) -> str:
        """Store one file as it is (an upload, an export); returns its key."""
        key = file_key(prefix, name)
        self._check(key)
        await self._storage.put(key, body, tags={CLASS_TAG: prefix.data_class.value}, content_type=content_type)
        return key

    async def read_file(self, prefix: LakePrefix, name: str) -> bytes:
        key = file_key(prefix, name)
        self._check(key)
        return await self._storage.get(key)

    def _check(self, key: str) -> None:
        if not self.layout.contains(key):  # unreachable through the layout; a guard against a future misuse
            raise InvalidLakePath("a lake key left its tenant's prefix")
