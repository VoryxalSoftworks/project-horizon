"""Demand history in the serving store (issue #393, 02-data-platform §4): the load of a snapshot's month files into
ClickHouse, at its commit and before a forecast run is published, and the pages of its rows.

A month file shared by several snapshots is loaded once (`demand_history`, by the file's SHA-256), and
`snapshot_files` lists each snapshot's files. The list is written after the files, so a snapshot whose files are all
listed can be read. The load is idempotent: the tenant's reader counts the rows of each file first, and a file that is
there is not sent again; an insert retried after a lost answer is dropped by its deduplication token. The table
remembers a token after retention deleted its rows, so the token holds the day: retention deletes nothing younger than
a week, and a file loaded again gets another one.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.clickhouse import ClickHouse, Credentials, Serving, TenantIdentities
from horizon.core.clickhouse_loads import (
    COLUMNS,
    KEY_VALUES,
    SERIES_ID,
    TENANT,
    ProjectionMismatch,
    complete,
    one_block,
    structure,
)
from horizon.core.http.errors import InvalidCursor
from horizon.core.http.pagination import KeyValue, PageParams, decode_cursor, encode_cursor, query_digest
from horizon.core.lake import TenantLake
from horizon.core.lake_files import LakeFile
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.ingestion.application.snapshots import get_snapshot
from horizon.modules.ingestion.domain.errors import SnapshotNotProjected
from horizon.modules.ingestion.domain.snapshots import DemandSnapshot
from horizon.modules.ingestion.infrastructure import serving_reads
from horizon.modules.ingestion.infrastructure.serving_reads import DemandRow, Position

MAX_SEARCH = 64  # characters of a code search
SEARCHED_AT_ONCE = 2_000_000  # rows a query of a search reads: within the reader's 10 s
FIRST_DAY, LAST_DAY = date(1970, 1, 1), date(2149, 6, 6)  # of a ClickHouse Date


@dataclass(frozen=True, slots=True)
class LoadedHistory:
    files: int
    rows: int


async def load_history(
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    snapshot: DemandSnapshot,
    beat: Callable[[], None] = lambda: None,
) -> LoadedHistory:
    """Load the snapshot's files that ClickHouse does not hold, list them as the snapshot's, and check both there.
    Raises `ProjectionMismatch` when the rows differ from the lake's."""
    reader, batch = await identities.reader(context.tenant_id), await identities.batch(context.tenant_id)
    files = [file for file in _files(snapshot) if file.rows]
    expected = {file.sha256: file.rows for file in files}
    what = f"snapshot {snapshot.id}"
    sent = complete(await _counts(clickhouse, reader, list(expected)), expected, what)
    today = datetime.now(UTC).date().isoformat()
    missing = [file for file in files if file.sha256 not in sent]
    async for file, data in TenantLake(storage, context).read_file_bytes(missing):
        schema = pq.read_schema(pa.BufferReader(pa.py_buffer(data)))  # the footer only
        sql = (  # names are constants or checked (structure); every value is a parameter
            f"INSERT INTO demand_history (tenant_id, source, series_id, {COLUMNS}, period_start, quantity, "  # noqa: S608
            "value, observation_state) "
            f"SELECT {TENANT}, {{source:String}}, {SERIES_ID}, {KEY_VALUES}, period_start, quantity, value, "
            f"observation_state FROM input('{structure(schema)}') FORMAT Parquet"
        )
        token = f"{context.tenant_id}:{file.sha256}:{today}"
        await clickhouse.insert(batch, sql, data, {"source": file.sha256}, one_block(file, token))
        beat()
    if expected:  # a snapshot listed twice: the table replaces duplicates, and readers use IN
        await clickhouse.execute(
            batch,
            f"INSERT INTO snapshot_files (tenant_id, snapshot_id, source) SELECT {TENANT}, {{snapshot:UUID}}, "
            "arrayJoin({sources:Array(String)}) SETTINGS insert_deduplicate = 0",  # listed again after a delete
            {"snapshot": snapshot.id, "sources": list(expected)},
        )
    listed = await clickhouse.query(reader, serving_reads.LISTED, {"snapshot": snapshot.id})
    if {str(row["source"]) for row in listed} != set(expected) or (
        await _counts(clickhouse, reader, list(expected)) != expected
    ):
        raise ProjectionMismatch(f"{what}: ClickHouse does not hold the lake's rows")
    return LoadedHistory(len(files), sum(expected.values()))


async def _counts(clickhouse: ClickHouse, reader: Credentials, sources: list[str]) -> dict[str, int]:
    """The rows ClickHouse holds of each file, counted as the tenant's reader, so under its row policy."""
    if not sources:
        return {}
    rows = await clickhouse.query(
        reader,
        "SELECT source, count() AS n FROM demand_history WHERE source IN {sources:Array(String)} GROUP BY source",
        {"sources": sources},
    )
    return {str(row["source"]): int(str(row["n"])) for row in rows}


def _files(snapshot: DemandSnapshot) -> list[LakeFile]:
    """The snapshot's files, by month; one listed twice is one."""
    return list({file.file.sha256: file.file for file in snapshot.files}.values())


async def list_rows(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    snapshot_id: UUID,
    page: PageParams,
    search: str | None = None,
) -> tuple[DemandSnapshot, list[DemandRow], str | None]:
    """The snapshot, one page of its rows and the next page's cursor: the newest month first, within a file by series
    and period (a month too large for one file has several). With `search`, only rows with a code that contains it
    (case ignored).

    The snapshot never changes, so a row's place is its file's position in it, its series and its period. Without a
    search the page asks only for the files that can fill it, which PostgreSQL counts; a search reads a bounded group
    of files at a time until the page is full."""
    snapshot = await get_snapshot(unit_of_work, context, snapshot_id)
    query = query_digest("demand-snapshot-rows", str(snapshot_id), search or "")
    files = [file for file in reversed(_files(snapshot)) if file.rows]
    after = _after(page.cursor, query, len(files))
    if not files:
        return snapshot, [], None
    places = {file.sha256: place for place, file in enumerate(files)}
    await _check_listed(serving, context, snapshot_id, set(places))
    found: list[DemandRow] = []
    place = 0 if after is None else after.file
    begun = None if after is None else (after.series_id, after.period_start)
    while place < len(files) and len(found) <= page.limit:
        wanted = page.limit + 1 - len(found)
        group = _enough(files[place:], SEARCHED_AT_ONCE if search else wanted)
        found += await serving_reads.rows(
            serving, context, [file.sha256 for file in group], begun, wanted, search or None
        )
        place, begun = place + len(group), None
    # Again: retention unlists a snapshot before it deletes rows, so these were all there when they were read.
    await _check_listed(serving, context, snapshot_id, set(places))
    if len(found) <= page.limit:
        return snapshot, found, None
    found = found[: page.limit]
    last = found[-1]
    key: list[KeyValue] = [places[last.source], last.series_id, last.period_start]
    return snapshot, found, encode_cursor(query, key)


async def _check_listed(serving: Serving, context: TenantContext, snapshot_id: UUID, files: set[str]) -> None:
    if await serving_reads.listed_sources(serving, context, snapshot_id) != files:
        raise SnapshotNotProjected("the snapshot's rows are not loaded; try again later")


def _enough(files: list[LakeFile], rows: int) -> list[LakeFile]:
    """The first of `files` that hold `rows` rows without counting the first one, which a page may have begun."""
    taken, held = files[:1], 0
    for file in files[1:]:
        if held >= rows:
            break
        taken.append(file)
        held += file.rows
    return taken


def _after(cursor: str | None, query: str, files: int) -> Position | None:
    if cursor is None:
        return None
    file, series_id, period_start = decode_cursor(cursor, query, [int, int, date])
    assert isinstance(file, int) and isinstance(series_id, int) and isinstance(period_start, date)
    known = 0 <= file < files and 0 <= series_id < 2**64  # a series id is a UInt64
    if not known or not FIRST_DAY <= period_start <= LAST_DAY:
        raise InvalidCursor("the cursor is not valid for this list")
    return Position(file, series_id, period_start)
