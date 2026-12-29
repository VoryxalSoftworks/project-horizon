"""The file of a forecast run (issues #151 and #478), from a lake in memory: its rows are worked out here one by one, so
a file that the export makes in blocks is compared with the whole one, byte by byte."""

from __future__ import annotations

import asyncio
import hashlib
import io
import random
import tracemalloc
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pyarrow as pa
import pytest

from horizon.core import lake as lakes
from horizon.core.canonical.contracts import DEMAND_HISTORY, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.core.lake import TenantLake
from horizon.core.lake_files import LakeFile
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.ml.backtest import BacktestSettings
from horizon.modules.forecasting.application import export_files
from horizon.modules.forecasting.application.backtesting import SELECTION, SELECTION_SCHEMA
from horizon.modules.forecasting.application.export_files import make_export
from horizon.modules.forecasting.application.forecast import FORECAST, forecast_schema
from horizon.modules.forecasting.application.profiling import CORRECTIONS, CORRECTIONS_SCHEMA
from horizon.modules.forecasting.application.run_tables import RunTables
from horizon.modules.forecasting.application.runs import RunSettings
from horizon.modules.forecasting.application.series_spill import SeriesSpill
from horizon.modules.forecasting.domain import exports as domain
from horizon.modules.forecasting.domain.errors import RunInputsChanged
from horizon.modules.forecasting.domain.exports import ExportFormat, ExportKind, ExportTooLarge
from horizon.modules.forecasting.domain.runs import RunStatus
from horizon.modules.forecasting.infrastructure import exports_table, runs_table
from horizon.modules.ingestion import api as ingestion

ACME = TenantContext(uuid.UUID("0190a0a0-0000-7000-8000-000000000001"))
RUN, EXPORT, SNAPSHOT = (uuid.UUID(int=n) for n in (1, 2, 3))
CREATED = datetime(2026, 12, 7, 6, tzinfo=UTC)
AS_OF, WINDOW, HORIZON = date(2026, 12, 7), 20, 3  # a Monday
WEEKS = [AS_OF - timedelta(weeks=WINDOW - n) for n in range(WINDOW + HORIZON)]
QUANTILES = {"p10": 0.5, "p50": 1.0, "p90": 1.5}
# In the order of their UTF-8 bytes, which is not the one of UTF-16, of numbers or of an alphabet.
CODES = ["-7", "10", "9", "=A1", "B", "a", "Á", "ｚ", "😀"]
type Series = tuple[str, str]
type Row = dict[str, Any]


class MemoryStorage(ObjectStorage):
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.keeps_exports = True

    async def put(self, key: str, body: Any, *, tags: Mapping[str, str], content_type: str) -> None:
        if self.keeps_exports or "/exports/" not in key:
            self.objects[key] = body.read()

    async def get(self, key: str) -> memoryview:
        return memoryview(self.objects[key])

    async def exists(self, key: str) -> bool:
        return key in self.objects


@dataclass
class Made:
    """A run's stored tables and the snapshot it names, as rows that a test may change before they are written."""

    series: list[Series]
    history: list[Row]
    corrections: list[Row]
    forecast: list[Row]
    selection: list[Row]
    rows_per_file: int = 25
    storage: MemoryStorage = field(default_factory=MemoryStorage)

    @classmethod
    def of(cls, series: list[Series], seed: int = 7) -> Made:
        choose = random.Random(seed)  # noqa: S311 - which cells the history has
        history, corrections, forecast, selection = [], [], [], []
        for place, (item, location) in enumerate(series):
            keys = {"item_code": item, "location_code": location}
            weeks = [*range(WINDOW)]
            for week in sorted(choose.sample(weeks, choose.randint(1, WINDOW))):
                state = choose.choice(["observed", "observed", "censored", "missing"])
                quantity = None if state == "missing" else float(place * 100 + week)
                row = {**keys, "period_start": WEEKS[week], "quantity": quantity, "observation_state": state}
                history.append(row)
                if choose.random() < 0.3:
                    corrections.append({**keys, "period_start": WEEKS[week], "corrected_quantity": week + 0.25})
            for lag in range(1, HORIZON + 1):
                point = place * 10 + lag + 0.5
                values = {"forecast": point} | {name: point * by for name, by in QUANTILES.items()}
                forecast.append({**keys, "model": "ets", "lag": lag, "period_start": WEEKS[WINDOW + lag - 1], **values})
            classes = {"demand_class": choose.choice(["smooth", None]), "value_class": choose.choice(["A", "B"])}
            selection.append({**keys, "model": choose.choice(["ets", "ets+lgbm"]), **classes})
        return cls(series, history, corrections, forecast, selection)

    def rows(self) -> list[Row]:
        """The rows of the file."""
        known = {(r["item_code"], r["location_code"], r["period_start"]): r for r in self.history}
        used = {(r["item_code"], r["location_code"], r["period_start"]): r for r in self.corrections}
        ahead = {(r["item_code"], r["location_code"], r["period_start"]): r for r in self.forecast}
        rows = []
        for (item, location), chosen in zip(self.series, self.selection, strict=True):
            names = {name: chosen[name] for name in ("model", "demand_class", "value_class")}
            for place, week in enumerate(WEEKS):
                row: Row = {"item_code": item, "location_code": location, "period_start": week}
                cell = (item, location, week)
                past = place < WINDOW
                state = known.get(cell, {}).get("observation_state", "missing") if past else None
                recorded = known.get(cell, {}).get("quantity") if past else None
                corrected = used.get(cell, {}).get("corrected_quantity", recorded) if past else None
                row |= {"kind": "history" if past else "forecast", "observation_state": state}
                row |= {"recorded_quantity": recorded, "quantity_used": corrected}
                row |= {name: None if past else ahead[cell][name] for name in ("forecast", *QUANTILES)}
                rows.append(row | names)
        return rows

    def file(self, fmt: ExportFormat) -> bytes:
        """The file of `rows`, written from blocks as the export's writers take them."""
        rows = self.rows()
        numbers = {"recorded_quantity", "quantity_used", "forecast", *QUANTILES}
        kinds = {"period_start": pa.date32()} | dict.fromkeys(numbers, pa.float64())
        schema = pa.schema({name: kinds.get(name, pa.string()) for name in rows[0]})
        size = export_files.BLOCK_SERIES * len(WEEKS)
        blocks = (pa.Table.from_pylist(rows[at : at + size], schema=schema) for at in range(0, len(rows), size))
        file = io.BytesIO()
        export_files._WRITERS[fmt](file, schema.names, blocks, "forecast", CREATED)
        return file.getvalue()

    async def store(self) -> tuple[Any, ...]:
        """Everything in the lake; the snapshot's files."""
        lake = TenantLake(self.storage, ACME)
        tables = RunTables(lake, RUN, b"inputs")
        for name, rows, schema in (
            (SELECTION, self.selection, SELECTION_SCHEMA),
            (FORECAST, self.forecast, forecast_schema((0.1, 0.5, 0.9))),
            (CORRECTIONS, self.corrections, CORRECTIONS_SCHEMA),
        ):
            await tables.write(name, _table(rows, schema))
        by_month: dict[date, list[Row]] = {}
        for row in self.history:
            by_month.setdefault(row["period_start"].replace(day=1), []).append(row)
        files = []
        prefix = lake.layout.curated("demand_history", SNAPSHOT)
        for month, rows in sorted(by_month.items()):
            random.Random(1).shuffle(rows)  # noqa: S311 - a snapshot's files are in no order of series
            periods = [row["period_start"] for row in rows]
            for part, at in enumerate(range(0, len(rows), self.rows_per_file)):
                table = _table(rows[at : at + self.rows_per_file], arrow_schema(DEMAND_HISTORY))
                written: list[LakeFile] = await lake.write_parts(prefix, f"{month:%Y-%m}-{part}", table)
                window = SimpleNamespace(first=min(periods), last=max(periods))
                files += [_File(month, window, one) for one in written]
        return tuple(files)


@dataclass(frozen=True)
class _File:
    month: date
    periods: Any
    file: LakeFile


@dataclass(frozen=True)
class _Snapshot:
    grain: Grain
    files: tuple[Any, ...]


class _Work:
    """A unit of work without a database: what is read of it is replaced."""

    def transaction(self, _: TenantContext) -> _Work:
        return self

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_: object) -> None:
        return None


def _table(rows: list[Row], schema: pa.Schema) -> pa.Table:
    """The rows in `schema`; what they do not say is null, or a plain value where the schema takes none."""

    def plain(one: pa.Field[pa.DataType]) -> Any:  # noqa: ANN401
        if one.nullable:
            return None
        return "x" if pa.types.is_string(one.type) else 0

    full = [{one.name: row.get(one.name, plain(one)) for one in schema} for row in rows]
    return pa.Table.from_pylist(full, schema=schema)


type Export = Callable[[Made, ExportFormat], bytes]


@pytest.fixture
def export(monkeypatch: pytest.MonkeyPatch) -> Export:
    """Makes the export of a run, whose database rows are given here; the file as it is in the lake."""
    settings = RunSettings(window=WINDOW, backtest=BacktestSettings(horizon=HORIZON, step=1, decision_lag=(1, 1)))
    run = SimpleNamespace(
        id=RUN,
        status=RunStatus.COMPLETED,
        snapshot_id=SNAPSHOT,
        as_of=AS_OF,
        horizon=HORIZON,
        configuration=settings.configuration(),
        created_at=CREATED,
    )

    def made(what: Made, fmt: ExportFormat) -> bytes:
        async def scenario() -> bytes:
            files = await what.store()
            asked = SimpleNamespace(
                run_id=RUN,
                release_id=None,
                plan=None,
                data_scope=None,
                kind=ExportKind.FORECAST,
                format=fmt,
                filename=f"f.{fmt}",
            )
            snapshot = _Snapshot(Grain(frozenset({"item_code", "location_code"}), "week"), files)

            def found(value: object) -> Callable[..., Any]:
                async def read(*_: object) -> object:
                    return value

                return read

            monkeypatch.setattr(exports_table, "get_export", found(asked))
            monkeypatch.setattr(runs_table, "get_run", found(run))
            monkeypatch.setattr(ingestion, "get_snapshot", found(snapshot))
            facts = await make_export(cast("Any", _Work()), what.storage, ACME, EXPORT)
            body = what.storage.objects.get(f"tenant={ACME.tenant_id}/exports/{EXPORT}/f.{fmt}", b"")
            if what.storage.keeps_exports:
                assert (facts.size, facts.sha256) == (len(body), hashlib.sha256(body).hexdigest())
            assert facts.rows == len(what.series) * len(WEEKS)
            return body

        return asyncio.run(scenario())

    return made


@pytest.fixture(autouse=True)
def small_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(export_files, "BLOCK_SERIES", 4)  # series, of 18
    monkeypatch.setattr(lakes, "PART_ROWS", 7)  # so that a lake part cuts the periods of a series


@pytest.fixture
def made() -> Made:
    return Made.of([(item, location) for item in CODES for location in ("L1", "L2")])


@pytest.mark.parametrize("fmt", list(ExportFormat))
def test_the_file_is_the_one_of_the_whole_run(export: Export, made: Made, fmt: ExportFormat) -> None:
    wanted = made.file(fmt)
    keys = {"item_code": "9", "location_code": "L1"}
    # Neither is of the run: a row before its window, and a correction of a series and of a period that it lacks.
    old = {**keys, "period_start": WEEKS[0] - timedelta(weeks=1), "quantity": 5.0, "observation_state": "observed"}
    made.history.append(old)
    made.corrections += [
        {"item_code": "Z", "location_code": "L1", "period_start": WEEKS[3], "corrected_quantity": 9.0},
        {**keys, "period_start": WEEKS[0] - timedelta(weeks=1), "corrected_quantity": 9.0},
    ]
    random.Random(3).shuffle(made.corrections)  # noqa: S311 - nothing says that they are in order

    assert export(made, fmt) == wanted


def test_a_run_of_one_block_and_one_without_corrections(export: Export) -> None:
    made = Made.of([("A", "L1"), ("A", "L2")])
    made.corrections = []

    assert export(made, ExportFormat.CSV) == made.file(ExportFormat.CSV)


def test_a_run_without_series_has_the_header_alone(export: Export) -> None:
    empty = Made([], [], [], [], [])

    header = export(empty, ExportFormat.CSV).decode().strip().split(",")

    assert header[:3] == ['"item_code"', '"location_code"', '"period_start"'] and '"p90"' in header


def test_parts_without_checksums_are_read(export: Export, made: Made, monkeypatch: pytest.MonkeyPatch) -> None:
    read = TenantLake.table_manifest

    async def older(self: TenantLake, prefix: lakes.LakePrefix) -> lakes.TableManifest:
        found = await read(self, prefix)
        parts = tuple(lakes.TablePart(part.name, part.rows, None) for part in found.parts)
        return lakes.TableManifest(found.rows, parts)

    monkeypatch.setattr(TenantLake, "table_manifest", older)

    assert export(made, ExportFormat.PARQUET) == made.file(ExportFormat.PARQUET)


def _lacks_a_series(made: Made) -> None:
    made.history = [row for row in made.history if row["item_code"] != "a"]


def _has_a_series_more(made: Made) -> None:
    made.history.append({**made.history[0], "item_code": "C"})  # between two of the run's


def _has_a_series_after_the_last(made: Made) -> None:
    made.history.append({**made.history[0], "item_code": "😀😀"})


def _has_a_series_before_the_first(made: Made) -> None:
    made.history.append({**made.history[0], "item_code": "!"})


def _two_series_change_places(made: Made) -> None:  # with the labels of the selection as they were
    made.forecast[:HORIZON], made.forecast[HORIZON : 2 * HORIZON] = (
        made.forecast[HORIZON : 2 * HORIZON],
        made.forecast[:HORIZON],
    )


def _the_selection_is_in_another_order(made: Made) -> None:
    made.selection[1], made.selection[2] = made.selection[2], made.selection[1]


def _the_blocks_are_in_another_order(made: Made) -> None:  # selection and forecast agree, and the limits go back
    made.selection = made.selection[4:8] + made.selection[:4] + made.selection[8:]
    cut = 4 * HORIZON
    made.forecast = made.forecast[cut : 2 * cut] + made.forecast[:cut] + made.forecast[2 * cut :]


def _other_periods_in_a_later_block(made: Made) -> None:
    for row in made.forecast[-HORIZON:]:
        row["period_start"] += timedelta(weeks=1)


def _a_whole_later_block_of_other_periods(made: Made) -> None:
    for row in made.forecast[-2 * HORIZON :]:  # the last block has two series
        row["period_start"] += timedelta(weeks=1)


def _a_lag_is_missing(made: Made) -> None:
    del made.forecast[-1]


def _a_series_is_not_forecast(made: Made) -> None:
    del made.forecast[-HORIZON:]


def _nothing_is_forecast(made: Made) -> None:
    made.forecast = []


def _nothing_is_selected(made: Made) -> None:
    made.selection, made.forecast = [], []


def _a_series_has_no_code(made: Made) -> None:
    made.selection[4]["item_code"] = None


@pytest.mark.parametrize(
    "broken",
    [
        _lacks_a_series,
        _has_a_series_more,
        _has_a_series_after_the_last,
        _has_a_series_before_the_first,
        _two_series_change_places,
        _the_selection_is_in_another_order,
        _the_blocks_are_in_another_order,
        _other_periods_in_a_later_block,
        _a_whole_later_block_of_other_periods,
        _a_lag_is_missing,
        _a_series_is_not_forecast,
        _nothing_is_forecast,
        _nothing_is_selected,
        _a_series_has_no_code,
    ],
)
def test_a_run_that_does_not_line_up_is_refused(export: Export, made: Made, broken: Callable[[Made], None]) -> None:
    broken(made)

    with pytest.raises(RunInputsChanged):
        export(made, ExportFormat.CSV)

    assert not [key for key in made.storage.objects if "/exports/" in key]


def test_rows_without_a_code_come_first_in_their_block() -> None:
    codes = [None, "", "A", None, "B", "", "C"]
    spill = SeriesSpill(io.BytesIO(), ["item_code", "location_code"], [("A", "L"), ("B", "L")])
    spill.add(pa.table({"item_code": pa.array(codes, pa.string()), "location_code": ["L"] * 7, "n": range(7)}))
    spill.finish()

    found = [spill.read(block) for block in range(2)]

    assert [None if one is None else one.column("n").to_pylist() for one in found] == [[0, 3, 1, 5, 2], [4, 6]]


def test_an_xlsx_refused_half_way_leaves_no_file_behind(
    export: Export, made: Made, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    _other_periods_in_a_later_block(made)

    with pytest.raises(RunInputsChanged):
        export(made, ExportFormat.XLSX)

    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


def test_an_xlsx_too_large_is_refused_before_the_history_is_read(
    export: Export, made: Made, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*_: object, **__: object) -> None:
        raise AssertionError("the history was read")

    monkeypatch.setattr(domain, "XLSX_ROWS", 50)
    monkeypatch.setattr(ingestion, "read_snapshot", never)

    with pytest.raises(ExportTooLarge):
        export(made, ExportFormat.XLSX)


@pytest.fixture
def arrow_pool() -> Iterator[Callable[[], pa.MemoryPool]]:
    before = pa.default_memory_pool()

    def fresh() -> pa.MemoryPool:
        pool = pa.proxy_memory_pool(before)
        pa.set_memory_pool(pool)
        return pool

    yield fresh
    pa.set_memory_pool(before)


def test_an_export_holds_a_few_blocks_whatever_the_size_of_the_run(
    export: Export, monkeypatch: pytest.MonkeyPatch, arrow_pool: Callable[[], pa.MemoryPool]
) -> None:
    monkeypatch.setattr(export_files, "BLOCK_SERIES", 50)
    monkeypatch.setattr(lakes, "PART_ROWS", 500)

    def peak(count: int) -> int:
        """What an export of `count` series takes at most, by Arrow and by Python and numpy."""
        made = Made.of([(f"I{place:05d}", "L1") for place in range(count)])
        made.rows_per_file, made.storage.keeps_exports = 500, False
        pool = arrow_pool()
        make, sizes = export_files.make_export, []

        async def measured(*args: Any) -> Any:  # noqa: ANN401
            tracemalloc.start()
            before = pool.bytes_allocated()
            try:
                return await make(*args)
            finally:
                sizes.append((pool.max_memory() or 0) - before + tracemalloc.get_traced_memory()[1])
                tracemalloc.stop()

        with monkeypatch.context() as patch:
            patch.setitem(globals(), "make_export", measured)
            export(made, ExportFormat.PARQUET)
        return sizes[0]

    peak(300)  # what the first export of a process allocates once
    small, large = peak(300), peak(2_400)

    assert large < 1.8 * small, (small, large)
