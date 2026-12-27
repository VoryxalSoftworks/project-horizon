"""The merge of a batch into a snapshot, against a plain model on randomised batches, in a lake in memory."""

import asyncio
import io
import random
import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pyarrow as pa
import pytest

from horizon.core.canonical.contracts import DEMAND_HISTORY, FactShape, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.core.ids import uuid7
from horizon.core.lake import LakePrefix, TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.modules.ingestion.application import snapshots
from horizon.modules.ingestion.application.snapshots import BatchRows, batch_in_pieces, merge, whole_batch
from horizon.modules.ingestion.domain.snapshots import (
    DemandSnapshot,
    Merged,
    PieceCutter,
    SnapshotFile,
    by_month,
    month_of,
    window_of,
)
from horizon.modules.ingestion.domain.window import Window

GRAIN = Grain(frozenset({"item_code"}), "day")
assert DEMAND_HISTORY.fact is not None
FACT: FactShape = DEMAND_HISTORY.fact
Rows = dict[tuple[str, date], float]


class MemoryStorage(ObjectStorage):
    def __init__(self) -> None:
        self.bucket = "memory"
        self.objects: dict[str, bytes] = {}
        self.reads: list[str] = []

    async def put(self, key: str, body: io.BytesIO, *, tags: object, content_type: str) -> None:  # type: ignore[override]
        assert key not in self.objects, "a file of a snapshot is written once"
        self.objects[key] = body.read()

    async def exists(self, key: str) -> bool:
        return key in self.objects

    async def get(self, key: str) -> memoryview:
        self.reads.append(key)
        return memoryview(self.objects[key])


def demand(rows: Rows) -> pa.Table:
    records = [
        {"period_start": day, "item_code": item, "quantity": quantity, "observation_state": "observed"}
        for (item, day), quantity in rows.items()
    ]
    return pa.Table.from_pylist(records, schema=arrow_schema(DEMAND_HISTORY))


def rows_of(tables: Iterable[pa.Table]) -> Rows:
    found: Rows = {}
    for table in tables:
        for row in table.to_pylist():
            key = (row["item_code"], row["period_start"])
            assert key not in found, "a row is in a snapshot once"
            found[key] = row["quantity"]
    return found


class History:
    """Commits batches one after the other, as `commit_batch` does, without its database."""

    def __init__(self, *, in_pieces: bool = False) -> None:
        self.in_pieces = in_pieces  # as the commit of a large batch
        self.storage = MemoryStorage()
        self.lake = TenantLake(self.storage, TenantContext(uuid.uuid4()))
        self.snapshots: list[DemandSnapshot] = []

    def commit(self, rows: Rows, window: Window | None = None) -> DemandSnapshot:
        base = self.snapshots[-1] if self.snapshots else None
        snapshot_id, batch_id, table = uuid7(), uuid7(), demand(rows)
        prefix = self.lake.layout.curated("demand_history", snapshot_id)
        before = () if base is None else base.files
        files, replaced = asyncio.run(self.merge(prefix, batch_id, table, before, window)).onto(before)
        self.snapshots.append(
            DemandSnapshot(
                id=snapshot_id,
                grain=GRAIN,
                version=len(self.snapshots) + 1,
                batch_id=batch_id,
                base_id=None if base is None else base.id,
                window=window or window_of(table, FACT),
                rows=sum(file.file.rows for file in files),
                rows_replaced=replaced,
                contract_version=1,
                created_at=datetime.now(UTC),
                files=files,
            )
        )
        return self.snapshots[-1]

    async def merge(
        self,
        prefix: LakePrefix,
        batch_id: uuid.UUID,
        table: pa.Table,
        base: Sequence[SnapshotFile],
        window: Window | None = None,
    ) -> Merged:
        def declared(rows: BatchRows) -> BatchRows:
            return rows if window is None else replace(rows, window=window)

        if not self.in_pieces:
            return await merge(self.lake, prefix, batch_id, declared(await whole_batch(table, FACT)), base, FACT)
        raw = self.lake.layout.raw("demand_history", date(2026, 1, 1), batch_id)
        await self.lake.write_table(raw, table)
        async with batch_in_pieces(self.lake, raw, FACT) as rows:
            return await merge(self.lake, prefix, batch_id, declared(rows), base, FACT)

    def read(self, snapshot: DemandSnapshot) -> Rows:
        async def tables() -> list[pa.Table]:
            return [table async for table in self.lake.read_files([file.file for file in snapshot.files])]

        return rows_of(asyncio.run(tables()))


@pytest.fixture
def small_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Parts of 7 rows, so that a month of test data is a large month."""
    monkeypatch.setattr("horizon.core.lake.PART_ROWS", 7)
    monkeypatch.setattr(snapshots, "PART_ROWS", 7)


@pytest.mark.parametrize(("seed", "in_pieces"), [*((n, False) for n in range(30)), *((n, True) for n in range(10))])
@pytest.mark.usefixtures("small_parts")
def test_snapshots_hold_what_a_plain_model_holds(seed: int, in_pieces: bool) -> None:
    rng = random.Random(seed)  # noqa: S311 - test data
    history, model, sources = History(in_pieces=in_pieces), Rows(), dict[tuple[str, date], uuid.UUID]()
    expected: list[Rows] = []
    for _ in range(15):
        start = date(2026, 1, 1) + timedelta(days=rng.randrange(rng.choice([20, 300])))
        days = [start + timedelta(days=n) for n in range(rng.choice([1, 10, 45, 120]))]
        batch = {(i, d): float(rng.randrange(100)) for i in "ABC" for d in days if rng.random() < 0.3}
        batch = batch or {("A", start): 1.0}
        first, last = min(d for _, d in batch), max(d for _, d in batch)
        kept = {key: value for key, value in model.items() if not first <= key[1] <= last}

        snapshot = history.commit(batch)

        assert snapshot.rows_replaced == len(model) - len(kept)
        model = {**kept, **batch}
        sources = {key: sources[key] for key in kept} | dict.fromkeys(batch, snapshot.batch_id)
        assert snapshot.rows == len(model)
        assert set(sources.values()) <= set(snapshot.source_batches)
        assert all(f.month == month_of(f.periods.first) == month_of(f.periods.last) for f in snapshot.files)
        expected.append(model)
    assert [history.read(snapshot) for snapshot in history.snapshots] == expected  # the earlier ones too


@pytest.mark.parametrize(("seed", "in_pieces"), [*((n, False) for n in range(30)), *((n, True) for n in range(10))])
@pytest.mark.usefixtures("small_parts")
def test_a_declared_window_is_replaced_whole(seed: int, in_pieces: bool) -> None:
    """Batches whose rows leave periods of their window empty, whole months at its ends included."""
    rng = random.Random(seed)  # noqa: S311 - test data
    history, model = History(in_pieces=in_pieces), Rows()
    for _ in range(15):
        first = date(2026, 1, 1) + timedelta(days=rng.randrange(200))
        window = Window(first, first + timedelta(days=rng.choice([0, 6, 40, 130])))
        days = [first + timedelta(days=n) for n in range((window.last - first).days + 1)]
        rows = {
            (i, d): float(rng.randrange(100)) for i in "ABC" for d in days if rng.random() < rng.choice([0.05, 0.5])
        }
        rows = rows or {("A", rng.choice(days)): 1.0}
        kept = {key: value for key, value in model.items() if not window.first <= key[1] <= window.last}

        snapshot = history.commit(rows, window)

        assert snapshot.rows_replaced == len(model) - len(kept)
        model = {**kept, **rows}
        assert history.read(snapshot) == model
        assert snapshot.rows == len(model)


def test_an_emptied_month_at_the_edge_keeps_its_rows_outside_the_window() -> None:
    history = History()
    first = history.commit({("A", date(2026, month, day)): 1.0 for month in (1, 2, 3) for day in (5, 25)})

    second = history.commit({("A", date(2026, 2, 5)): 2.0}, Window(date(2026, 1, 20), date(2026, 3, 10)))

    assert history.read(second) == {
        ("A", date(2026, 1, 5)): 1.0,
        ("A", date(2026, 2, 5)): 2.0,
        ("A", date(2026, 3, 25)): 1.0,
    }
    assert {f.month: f.batch_ids for f in second.files}[date(2026, 1, 1)] == (first.batch_id,)


def test_a_correction_reads_two_months_at_most_and_shares_the_rest() -> None:
    history = History()
    days = [date(2024, 1, 1) + timedelta(days=n) for n in range(730)]
    first = history.commit({("A", day): 1.0 for day in days})
    history.storage.reads.clear()

    second = history.commit({("A", day): 2.0 for day in days if date(2025, 3, 10) <= day <= date(2025, 6, 20)})

    assert [key.rsplit("/", 1)[1] for key in history.storage.reads] == [
        "2025-03-00000.parquet",
        "2025-06-00000.parquet",
    ]
    shared = {file.file.key for file in first.files} & {file.file.key for file in second.files}
    assert (len(first.files), len(second.files), len(shared)) == (24, 24, 20)
    by = {file.month: set(file.batch_ids) for file in second.files}
    assert by[date(2025, 2, 1)] == {first.batch_id}
    assert by[date(2025, 3, 1)] == {first.batch_id, second.batch_id}
    assert by[date(2025, 4, 1)] == {second.batch_id}
    assert second.source_batches == (first.batch_id, second.batch_id)


@pytest.mark.usefixtures("small_parts")
def test_a_day_added_to_a_large_month_reads_and_rewrites_none_of_it() -> None:
    history = History()
    items = [f"SKU{n}" for n in range(5)]
    for day in range(1, 21):
        history.commit({(item, date(2026, 1, day)): 1.0 for item in items})
    month = history.snapshots[-1]
    history.storage.reads.clear()

    new_day = history.commit({(item, date(2026, 1, 21)): 1.0 for item in items})
    assert {file.file for file in month.files} < {file.file for file in new_day.files}

    corrected = history.commit({(item, date(2026, 1, 10)): 2.0 for item in items})
    assert corrected.rows_replaced == 5 and len(corrected.files) == len(new_day.files) <= 21
    assert history.storage.reads == []


@pytest.mark.usefixtures("small_parts")
def test_a_large_month_rewrites_only_the_files_the_window_cuts() -> None:
    history = History()
    for first, last in ((1, 10), (11, 20), (21, 31)):
        history.commit({(i, date(2026, 1, day)): 1.0 for i in "ABC" for day in range(first, last + 1)})
    before = history.snapshots[-1]
    history.storage.reads.clear()

    after = history.commit({(i, date(2026, 1, day)): 2.0 for i in "ABC" for day in (15, 16)})

    cut = {
        f.file.key for f in before.files if f.periods.first <= date(2026, 1, 16) and f.periods.last >= date(2026, 1, 15)
    }
    assert set(history.storage.reads) == cut and len(cut) < len(before.files)
    assert {f.file.key for f in before.files} - cut < {f.file.key for f in after.files}
    assert after.rows == before.rows and after.rows_replaced == 6


@pytest.mark.usefixtures("small_parts")
def test_a_large_month_that_becomes_small_is_one_file_again() -> None:
    history = History()
    first = history.commit({("A", date(2026, 1, day)): 1.0 for day in range(1, 21)})

    last = history.commit({("A", date(2026, 1, 1)): 2.0, ("A", date(2026, 1, 20)): 2.0})

    assert (len(first.files), len(last.files), last.rows) == (3, 1, 2)


def test_a_merge_fits_every_base_with_the_same_edge_months() -> None:
    history = History()
    first = history.commit({("A", date(2026, month, 10)): 1.0 for month in (1, 2, 3)})
    prefix = history.lake.layout.curated("demand_history", uuid7())
    batch = demand({("A", date(2026, 2, 20)): 5.0})
    merged = asyncio.run(history.merge(prefix, uuid7(), batch, first.files))

    other_month = history.commit({("A", date(2026, 3, 20)): 2.0})
    assert merged.fits(other_month.files)
    files, replaced = merged.onto(other_month.files)
    assert (sum(file.file.rows for file in files), replaced) == (5, 0)  # the rows of both batches

    same_month = history.commit({("A", date(2026, 2, 1)): 2.0})
    assert not merged.fits(same_month.files)


def test_a_batch_that_replaces_everything_leaves_no_old_source() -> None:
    history = History()
    history.commit({("A", date(2026, 1, 10)): 1.0, ("B", date(2026, 2, 3)): 1.0})

    second = history.commit({("A", date(2026, 1, 1)): 5.0, ("A", date(2026, 2, 28)): 6.0})

    assert second.source_batches == (second.batch_id,) and second.rows_replaced == 2
    assert history.read(second) == {("A", date(2026, 1, 1)): 5.0, ("A", date(2026, 2, 28)): 6.0}


def test_a_batch_without_rows_changes_nothing() -> None:
    history = History()
    first = history.commit({("A", date(2026, 1, 10)): 1.0})

    second = history.commit({})

    assert second.files == first.files and second.window is None and second.rows_replaced == 0


def test_a_month_keeps_each_series_together_in_time_order() -> None:
    rows = {(item, date(2026, month, day)): 1.0 for day in (9, 2) for month in (2, 1) for item in "BA"}

    months = by_month(demand(rows), FACT)

    assert [month for month, _ in months] == [date(2026, 1, 1), date(2026, 2, 1)]
    assert [(r["item_code"], r["period_start"].day) for r in months[0][1].to_pylist()] == [
        ("A", 2),
        ("A", 9),
        ("B", 2),
        ("B", 9),
    ]


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.usefixtures("small_parts")
def test_a_commit_in_pieces_makes_the_same_snapshot(seed: int) -> None:
    """The same batches, whole and in pieces, one after the other: the same rows, window and replaced rows,
    and the same files for the months that fit one."""
    rng = random.Random(seed)  # noqa: S311 - test data
    whole, split = History(), History(in_pieces=True)
    for _ in range(6):
        start = date(2026, 1, 1) + timedelta(days=rng.randrange(60))
        days = [start + timedelta(days=n) for n in range(rng.choice([1, 20, 90]))]
        batch = {(f"SKU{i}", d): float(rng.randrange(100)) for i in range(4) for d in days if rng.random() < 0.4}
        batch = dict(rng.sample(sorted(batch.items()), len(batch)))  # in no order

        one, other = whole.commit(batch), split.commit(batch)

        assert (one.window, one.rows, one.rows_replaced) == (other.window, other.rows, other.rows_replaced)
        assert whole.read(one) == split.read(other)
        for month in {file.month for file in one.files}:
            single, several = ([f for f in s.files if f.month == month] for s in (one, other))
            if len(single) == 1:
                assert [f.file.sha256 for f in single] == [f.file.sha256 for f in several]
        for file in other.files:  # what a file says of its periods covers its rows
            days_in_it = [day for _, day in split.read(replace(other, files=(file,)))]
            assert file.file.rows <= 7 and file.periods.first <= min(days_in_it) <= max(days_in_it) <= file.periods.last


@pytest.mark.parametrize("order", ["sorted", "shuffled", "one item"])
def test_pieces_are_of_about_the_same_size_and_in_order(order: str) -> None:
    rng = random.Random(3)  # noqa: S311 - test data
    codes = [("SKU" if order == "one item" else f"SKU{n // 9:05d}", f"L{n:05d}") for n in range(20_000)]
    series = [(item, place if rng.random() < 0.95 else None, n) for n, (item, place) in enumerate(codes)]
    if order == "shuffled":
        rng.shuffle(series)
    records = [
        {"period_start": date(2026, 1, 1), "item_code": item, "location_code": place, "observation_state": "observed"}
        for item, place, _ in series
    ]
    records += [{"period_start": date(2026, month, 1), "item_code": "A", "observation_state": "x"} for month in (2, 3)]
    table = pa.Table.from_pylist(records, schema=arrow_schema(DEMAND_HISTORY))
    cutter = PieceCutter(FACT, 1_000, table.num_rows)
    for start in range(0, table.num_rows, 3_000):
        cutter.count(table.slice(start, 3_000))
    cutter.cut()

    piece = cutter.pieces(table).to_pylist()

    assert cutter.is_cut(date(2026, 1, 1)) and not cutter.is_cut(date(2026, 2, 1))
    assert piece[-1] == piece[-2] == max(piece)  # two small months share the last piece
    # The rows of a piece come before those of the next, as `by_month` orders them: without a code last.
    ordered = sorted(zip(series, piece, strict=False), key=lambda one: (one[0][0], one[0][1] is None, one[0][1] or ""))
    assert [number for _, number in ordered] == sorted(piece[:-2])
    if order != "one item":  # there, the rows without a location are repeated keys, which no cut can part
        sizes = Counter(piece[:-2])
        assert len(sizes) == 23 and max(sizes.values()) <= 1_000
