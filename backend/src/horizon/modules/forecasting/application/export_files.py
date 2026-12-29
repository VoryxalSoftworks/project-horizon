"""The files of a forecast run's exports (issue #151), made on the worker from the run's stored results.

- `forecast`: one row per series and period, the history the run used and then its forecast. History rows have
  the recorded quantity, its state and the quantity after the run's cleansing (the `corrections` table); forecast
  rows have the point forecast and its quantiles. Every row names the series' chosen models (`ets+lgbm+tsb`) and
  classes. A long layout: a pivot on `period_start` gives the spreadsheet's one row per series.
- `holdout`: one row per segment and lag range of the holdout window, the chosen models' WAPE, bias and MASE next
  to seasonal naive's, from the run's `backtest_scores`.
- `plan` (issue #314): one row per series and period of a plan version. The planning module reads them (`PlanRows`).
- `release` (issue #46): one row per purchase of a release, for the ERP. The inventory module reads them.

A run's export comes from the run's tables and the demand snapshot it names, which never change, so an export
made twice has the same rows, and a run made by older method versions is exported too. A run is never held whole
(issue #478): the file is made in blocks of series, and each block reads its own rows of the run's tables, which are in
the order of the series, and of the history, which is not and goes through a temporary file first (`SeriesSpill`). The
file is written to the worker's temporary disk, then sent to the lake: one that is refused at a later block is not sent.

Cells are data, never formulas: XLSX cells are written as strings or numbers, and a CSV text cell that a
spreadsheet would read as a formula (it starts with `=`, `+`, `-`, `@`, a tab or a carriage return) gets a
leading `'`. Codes come from tenant uploads. Parquet keeps every value as written, with its type (text, date,
number, boolean, null): its readers are BI tools and data lakes, which never evaluate a cell. Each block is one
row group (zstd), so a Parquet export, like a CSV, is never held whole and has no row limit.
"""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterator
from contextlib import ExitStack, aclosing, closing
from dataclasses import dataclass
from datetime import date, datetime
from itertools import pairwise
from typing import IO, Any
from uuid import UUID

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
import xlsxwriter  # type: ignore[import-untyped]  # the package ships no type hints

from horizon.core.data_scope import DataScope
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml.backtest import BENCHMARK
from horizon.ml.panel import CENSORED, MISSING, OBSERVED, Panel, PanelBuilder, Periods
from horizon.modules.forecasting.application.backtesting import SCORES, SELECTION
from horizon.modules.forecasting.application.forecast import FORECAST
from horizon.modules.forecasting.application.profiling import CORRECTIONS
from horizon.modules.forecasting.application.run_tables import RunRows, history_files, read_run_table
from horizon.modules.forecasting.application.runs import RunSettings, get_run
from horizon.modules.forecasting.application.series_spill import Codes, SeriesSpill
from horizon.modules.forecasting.domain import exports as domain
from horizon.modules.forecasting.domain.errors import RunInputsChanged
from horizon.modules.forecasting.domain.runs import RunAccuracy, RunNotCompleted, RunNotFound, RunRecord, RunStatus
from horizon.modules.forecasting.infrastructure import exports_table, runs_table
from horizon.modules.ingestion import api as ingestion

BLOCK_SERIES = 2_000  # series per block of the forecast export
XLSX_BATCH = 4_096  # rows turned into Python values at a time for a worksheet
_FORMULA = "^[=+\\-@\t\r]"  # what a spreadsheet would read as the start of a formula
_STATES = {MISSING: "missing", OBSERVED: "observed", CENSORED: "censored"}
_CHOSEN = "chosen"
_OTHER_SERIES = "the run's forecast is not of the series of its snapshot"


# The rows of a plan version with its edits up to a `seq`: `planning.api.read_plan_rows`, bound to a worker's clients.
# The worker passes it in, since the modules do not import each other. The writer's thread asks for the blocks.
# The last argument is the data scope of whoever asked: the rows are then those inside.
PlanRows = Callable[[TenantContext, UUID, int, DataScope | None], Awaitable[tuple[list[str], Generator[pa.Table], int]]]


# The lines of a purchase release: `inventory.api.read_release_rows`, passed in as the plan's rows are.
ReleaseRows = Callable[[TenantContext, UUID], Awaitable[tuple[list[str], Generator[pa.Table], int]]]


@dataclass(frozen=True, slots=True)
class ExportFile:
    rows: int  # data rows, the header left out
    size: int
    sha256: str


async def make_export(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    export_id: UUID,
    plan_rows: PlanRows | None = None,
    release_rows: ReleaseRows | None = None,
) -> ExportFile:
    """Write the export's file to `exports/{export_id}/` and return its facts. Raises `ExportTooLarge` when an XLSX
    would not fit in a worksheet, and `RunNotCompleted` for a run that is not completed."""
    async with unit_of_work.transaction(context) as connection:
        export = await exports_table.get_export(connection, export_id)
        if export is None:
            raise domain.ExportNotFound("no such export")
        run = None if export.run_id is None else await runs_table.get_run(connection, export.run_id)
    if export.release_id is None:
        if run is None:
            raise RunNotFound("no such forecast run")
        if run.status is not RunStatus.COMPLETED:
            raise RunNotCompleted("only a completed run is exported")

    def fits(rows: int) -> None:
        if export.format is domain.ExportFormat.XLSX and rows + 1 > domain.XLSX_ROWS:
            raise domain.ExportTooLarge(f"{rows} rows do not fit in one worksheet; export it as CSV or Parquet")

    if export.data_scope is not None and export.plan is None:
        raise RuntimeError("only the export of a plan has a part for a limited member")

    with ExitStack() as opened:
        if run is None:
            if release_rows is None or export.release_id is None:
                raise RuntimeError("this worker has no reader of purchase releases")
            header, blocks, rows = await release_rows(context, export.release_id)
        elif export.plan is not None:
            if plan_rows is None:
                raise RuntimeError("the export of a plan needs ClickHouse: set HORIZON_CH_URL and HORIZON_CH_KEY")
            header, blocks, rows = await plan_rows(
                context, export.plan.version_id, export.plan.edits_seq, export.data_scope
            )
        elif export.kind is domain.ExportKind.HOLDOUT:
            header, blocks, rows = await _holdout(storage, context, run)
        else:
            header, blocks, rows = await _forecast(unit_of_work, storage, context, run, fits, opened)
        fits(rows)
        file = opened.enter_context(tempfile.TemporaryFile())
        writer = _WRITERS[export.format]

        made_at = export.created_at if run is None else run.created_at

        def write() -> None:
            with closing(blocks):  # in this thread: they end what they read
                writer(file, header, blocks, export.kind.value, made_at)

        await asyncio.to_thread(write)
        size, digest = await asyncio.to_thread(_digest, file)
        file.seek(0)
        lake = TenantLake(storage, context)
        content_type = domain.CONTENT_TYPES[export.format]
        await lake.write_file(lake.layout.exports(export_id), export.filename, file, content_type)
    return ExportFile(rows=rows, size=size, sha256=digest)


# ---- the holdout report ----------------------------------------------------------------------------------- #

HOLDOUT_SCHEMA = pa.schema(
    [  # type: ignore[arg-type]  # pyarrow-stubs read a list of fields as list[object]
        pa.field("scope", pa.string()),  # all, a demand class, unclassified or value_a
        pa.field("lag_first", pa.int64()),
        pa.field("lag_last", pa.int64()),
        pa.field("decision_lag", pa.bool_()),  # the lags that choose the model
        pa.field("series", pa.int64()),
        pa.field("demand", pa.float64()),
        pa.field("wape", pa.float64()),
        pa.field("bias", pa.float64()),
        pa.field("mase", pa.float64()),
        pa.field("seasonal_naive_wape", pa.float64()),
        pa.field("seasonal_naive_bias", pa.float64()),
        pa.field("seasonal_naive_mase", pa.float64()),
        pa.field("wape_vs_seasonal_naive", pa.float64()),  # below zero: the chosen models beat the floor
    ]
)


async def _holdout(
    storage: ObjectStorage, context: TenantContext, run: RunRecord
) -> tuple[list[str], Generator[pa.Table], int]:
    scores = await read_run_table(storage, context, run.id, SCORES)
    table = holdout_report(scores, RunSettings.recorded(run.configuration).backtest.decision_lag)
    return table.column_names, (one for one in [table]), table.num_rows


def holdout_report(scores: pa.Table, decision_lag: tuple[int, int]) -> pa.Table:
    """The holdout rows of `backtest_scores`, the chosen models next to seasonal naive, in the order they come."""
    holdout = scores.filter(pc.equal(scores.column("window"), pa.scalar("holdout"))).to_pylist()
    naive = {(r["scope"], r["lag_first"], r["lag_last"]): r for r in holdout if r["model"] == BENCHMARK}
    rows = []
    for row in holdout:
        if row["model"] != _CHOSEN:
            continue
        floor = naive.get((row["scope"], row["lag_first"], row["lag_last"]), {})
        wape, floor_wape = row["wape"], floor.get("wape")
        rows.append(
            {
                "scope": row["scope"],
                "lag_first": row["lag_first"],
                "lag_last": row["lag_last"],
                "decision_lag": (row["lag_first"], row["lag_last"]) == tuple(decision_lag),
                "series": row["series"],
                "demand": row["demand"],
                "wape": wape,
                "bias": row["bias"],
                "mase": row["mase"],
                "seasonal_naive_wape": floor_wape,
                "seasonal_naive_bias": floor.get("bias"),
                "seasonal_naive_mase": floor.get("mase"),
                "wape_vs_seasonal_naive": None if wape is None or floor_wape is None else wape - floor_wape,
            }
        )
    return pa.Table.from_pylist(rows, schema=HOLDOUT_SCHEMA)


async def holdout_accuracy(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, run_id: UUID
) -> RunAccuracy | None:
    """The run's holdout error over every series at its decision lag, from its backtest scores: what the forecast
    review shows (04-forecasting-engine §12.1). None when the holdout has no row at that lag."""
    run = await get_run(unit_of_work, context, run_id)
    scores = await read_run_table(storage, context, run.id, SCORES)
    return accuracy_at_decision_lag(
        holdout_report(scores, RunSettings.from_configuration(run.configuration).backtest.decision_lag)
    )


def accuracy_at_decision_lag(report: pa.Table) -> RunAccuracy | None:
    for row in report.to_pylist():
        if row["scope"] == "all" and row["decision_lag"]:
            return RunAccuracy(
                lag_first=row["lag_first"],
                lag_last=row["lag_last"],
                series=row["series"],
                demand=row["demand"],
                wape=row["wape"],
                bias=row["bias"],
                seasonal_naive_wape=row["seasonal_naive_wape"],
                seasonal_naive_bias=row["seasonal_naive_bias"],
            )
    return None


# ---- the forecast with its history ------------------------------------------------------------------------ #


async def _forecast(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    run: RunRecord,
    fits: Callable[[int], None],
    opened: ExitStack,
) -> tuple[list[str], Generator[pa.Table], int]:
    """The header, the blocks and how many rows they have. The blocks are for a thread other than the event loop's; they
    end in a `RunInputsChanged` where the run does not line up with its snapshot. Their temporary files are in
    `opened`."""
    settings = RunSettings.recorded(run.configuration)
    lake = TenantLake(storage, context)
    count, predicted = [
        (await lake.table_manifest(lake.layout.forecast_run_table(run.id, name))).rows for name in (SELECTION, FORECAST)
    ]
    fits(count * (settings.window + run.horizon))  # before the history is read
    horizon = predicted // count if count else 0  # the selection has a row per series
    if predicted != count * horizon or (count and not horizon):
        raise RunInputsChanged(_OTHER_SERIES)
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    keys = sorted(snapshot.grain.keys)  # a panel's order
    starts = await _starts(lake, run.id, keys)

    def builder() -> PanelBuilder:
        return PanelBuilder(snapshot.grain, as_of=run.as_of, window=settings.window)

    window = builder()
    files = history_files(storage, context, snapshot, window.first_period, window.last_period)
    history = SeriesSpill(opened.enter_context(tempfile.TemporaryFile()), keys, starts)
    await _spill(history, files, keys, {"quantity": pa.float64(), "observation_state": pa.string()})
    parts = lake.read_parts(lake.layout.forecast_run_table(run.id, CORRECTIONS))
    corrections = SeriesSpill(opened.enter_context(tempfile.TemporaryFile()), keys, starts)
    await _spill(corrections, parts, keys, {"corrected_quantity": pa.float64()})
    forecasts = lake.layout.forecast_run_table(run.id, FORECAST)
    async with aclosing(lake.read_parts(forecasts)) as parts:  # the first one alone, for its columns
        shape = ForecastShape.of(keys, horizon, (await anext(parts)).column_names)
    loop = asyncio.get_running_loop()

    def blocks() -> Generator[pa.Table]:
        future: Periods | None = None
        selection = RunRows(lake.read_parts(lake.layout.forecast_run_table(run.id, SELECTION)), loop)
        forecast = RunRows(lake.read_parts(forecasts), loop)
        with closing(selection), closing(forecast):
            for block, start in enumerate(range(0, max(count, 1), BLOCK_SERIES)):
                size = min(BLOCK_SERIES, count - start)
                made = builder()
                if (rows := history.read(block)) is not None:
                    made.add(rows)
                panel = made.build()
                used = _used_quantity(panel, corrections.read(block))
                ahead = forecast.take(size * horizon)
                if future is None:
                    future = _days(ahead.slice(0, horizon))
                table = shape.block(panel, used, ahead, selection.take(size), future)
                if size:  # a run without series has the header alone
                    yield table

    return shape.header, blocks(), count * settings.window + predicted


async def _spill(
    spill: SeriesSpill, tables: AsyncGenerator[pa.Table], keys: list[str], values: dict[str, pa.DataType]
) -> None:
    types = dict.fromkeys(keys, pa.string()) | {"period_start": pa.date32()} | values
    schema = pa.schema([pa.field(name, kind) for name, kind in types.items()])
    async with aclosing(tables):
        async for rows in tables:
            await asyncio.to_thread(spill.add, rows.select(schema.names).cast(schema))
    await asyncio.to_thread(spill.finish)


async def _starts(lake: TenantLake, run_id: UUID, keys: list[str]) -> list[Codes]:
    """The codes of the first series of each block. The run's series are in the order of their codes; raises
    `RunInputsChanged` when these are not, since they could not cut the history."""
    starts: list[Codes] = []
    seen = 0
    async with aclosing(lake.read_parts(lake.layout.forecast_run_table(run_id, SELECTION))) as parts:
        async for part in parts:
            first = pa.array(range(-seen % BLOCK_SERIES, part.num_rows, BLOCK_SERIES), pa.int64())
            starts += [tuple(row[key] for key in keys) for row in part.select(keys).take(first).to_pylist()]
            seen += part.num_rows
    if any(code is None for codes in starts for code in codes) or any(a >= b for a, b in pairwise(starts)):
        raise RunInputsChanged(_OTHER_SERIES)
    return starts


def _used_quantity(panel: Panel, corrections: pa.Table | None) -> npt.NDArray[np.float64]:
    """The panel's quantity with the run's corrections in place: what the models were fitted on."""
    used = np.array(panel.quantity, dtype=np.float64, copy=True)
    if corrections is None:
        return used
    keys = panel.series.column_names
    index = panel.series.append_column("__series", pa.array(np.arange(len(panel.series), dtype=np.int64)))
    joined = corrections.select([*keys, "period_start", "corrected_quantity"]).join(
        index, keys, join_type="inner"
    )  # a series the panel lacks: none
    periods = np.asarray(panel.periods, dtype="datetime64[D]")
    days = np.asarray(joined.column("period_start").to_numpy(zero_copy_only=False), dtype="datetime64[D]")
    at = np.searchsorted(periods, days)
    inside = (at < len(periods)) & (periods[np.minimum(at, len(periods) - 1)] == days)
    series = np.asarray(joined.column("__series"), dtype=np.int64)
    used[series[inside], at[inside]] = np.asarray(joined.column("corrected_quantity"), dtype=np.float64)[inside]
    return used


@dataclass(frozen=True, slots=True)
class ForecastShape:
    """The columns of the file, and its rows a block of series at a time. The run's forecast and selection are in the
    panel's series order (the run checked it when it forecast), `horizon` forecast rows per series, the same periods for
    each. Every row is checked: a forecast that does not line up raises `RunInputsChanged`, never mislabels a row."""

    keys: list[str]
    horizon: int
    quantiles: list[str]

    @classmethod
    def of(cls, keys: list[str], horizon: int, columns: list[str]) -> ForecastShape:
        """`columns` are those of the run's forecast."""
        quantiles = [name for name in columns if name.startswith("p") and name[1:].replace(".", "").isdigit()]
        return cls(keys, horizon, quantiles)

    @property
    def header(self) -> list[str]:
        return [
            *self.keys,
            "period_start",
            "kind",
            "observation_state",
            "recorded_quantity",
            "quantity_used",
            "forecast",
            *self.quantiles,
            "model",
            "demand_class",
            "value_class",
        ]

    def block(
        self, panel: Panel, used: npt.NDArray[np.float64], forecast: pa.Table, selection: pa.Table, future: Periods
    ) -> pa.Table:
        """The rows of the panel's series, each one's history and then its forecast, which is of the periods `future`.
        `forecast` and `selection` are the run's rows that should be of these series."""
        if not _aligned(panel, forecast, selection, future):
            raise RunInputsChanged(_OTHER_SERIES)
        count, history, horizon = len(panel.series), len(panel.periods), self.horizon
        width = history + horizon
        periods = np.concatenate([np.asarray(panel.periods, dtype="datetime64[D]"), future])
        gap = np.full((count, horizon), np.nan)
        recorded = np.concatenate([panel.quantity, gap], axis=1).ravel()
        corrected = np.concatenate([used, gap], axis=1).ravel()
        states = np.concatenate([panel.state.astype(np.int64), np.full((count, horizon), -1)], axis=1)
        repeat = pa.array(np.repeat(np.arange(count, dtype=np.int64), width), pa.int64())
        columns: dict[str, Any] = {
            name: pc.take(panel.series.column(name), repeat).combine_chunks() for name in self.keys
        }
        columns["period_start"] = pa.array(np.tile(periods, count))
        columns["kind"] = pa.array(np.tile(np.array(["history"] * history + ["forecast"] * horizon), count))
        names = np.array([_STATES.get(int(code)) for code in range(-1, 3)], dtype=object)
        columns["observation_state"] = pa.array(names[states.ravel() + 1], pa.string())
        columns["recorded_quantity"] = _nullable(recorded)
        columns["quantity_used"] = _nullable(corrected)
        for name in ["forecast", *self.quantiles]:
            values = np.asarray(forecast.column(name), dtype=np.float64).reshape(count, horizon)
            columns[name] = _nullable(np.concatenate([np.full((count, history), np.nan), values], axis=1).ravel())
        for name in ("model", "demand_class", "value_class"):
            columns[name] = pc.take(selection.column(name), repeat).combine_chunks()
        return pa.table(columns)


def _aligned(panel: Panel, forecast: pa.Table, selection: pa.Table, future: Periods) -> bool:
    keys, count, horizon = panel.series.column_names, len(panel.series), len(future)
    if forecast.num_rows != count * horizon or selection.num_rows != count:
        return False
    each = pa.array(np.repeat(np.arange(count, dtype=np.int64), horizon), pa.int64())
    return bool(
        forecast.select(keys).cast(panel.series.schema).equals(panel.series.take(each))
        and np.array_equal(_days(forecast), np.tile(future, count))  # the same periods for each
        and selection.select(keys).cast(panel.series.schema).equals(panel.series)
    )


def _days(forecast: pa.Table) -> Periods:
    return np.asarray(forecast.column("period_start").to_numpy(zero_copy_only=False), dtype="datetime64[D]")


def _nullable(values: npt.NDArray[np.float64]) -> pa.Array[pa.Scalar[pa.DataType]]:
    """Missing, NaN or infinite: an empty cell (a worksheet holds no infinity)."""
    return pa.array(np.where(np.isfinite(values), values, 0.0), pa.float64(), mask=~np.isfinite(values))


def _as_data(table: pa.Table) -> pa.Table:
    """Text cells a spreadsheet would run as formulas, with a leading `'`: shown as text, never evaluated."""
    columns = []
    for column in table.columns:
        if pa.types.is_string(column.type) or pa.types.is_large_string(column.type):
            risky = pc.fill_null(pc.match_substring_regex(column, _FORMULA), pa.scalar(False))
            quoted = pc.binary_join_element_wise(pa.scalar("'"), column, pa.scalar(""))  # type: ignore[call-overload]
            column = pc.if_else(risky, quoted, column)
        columns.append(column)
    return pa.table(columns, names=table.column_names)


# ---- writing -------------------------------------------------------------------------------------------------- #


def _write_csv(file: IO[bytes], header: list[str], blocks: Iterator[pa.Table], sheet: str, created: datetime) -> None:
    del sheet, created  # a CSV has neither
    writer: pacsv.CSVWriter | None = None
    for block in blocks:
        table = _as_data(block.select(header))
        if writer is None:
            writer = pacsv.CSVWriter(file, table.schema)
        writer.write_table(table)
    if writer is None:  # no series: the header alone
        file.write((",".join(f'"{name}"' for name in header) + "\n").encode())
    else:
        writer.close()


def _write_xlsx(file: IO[bytes], header: list[str], blocks: Iterator[pa.Table], sheet: str, created: datetime) -> None:
    """One worksheet, written row by row (`constant_memory`), with the header frozen. The workbook's date is the
    run's, so the same export written twice has the same bytes."""
    # Its rows wait in a temporary file, which xlsxwriter leaves behind when a block fails: its directory goes.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        options = {"constant_memory": True, "in_memory": False, "tmpdir": directory}
        workbook = xlsxwriter.Workbook(file, options)
        workbook.set_properties({"created": created.replace(tzinfo=None)})
        bold = workbook.add_format({"bold": True})
        dates = workbook.add_format({"num_format": "yyyy-mm-dd"})
        sheet_ = workbook.add_worksheet(sheet)
        try:
            sheet_.freeze_panes(1, 0)
            sheet_.write_row(0, 0, header, bold)
            row = 1
            for block in blocks:
                for batch in block.select(header).to_batches(max_chunksize=XLSX_BATCH):
                    for record in batch.to_pylist():
                        for column, name in enumerate(header):
                            _write_cell(sheet_, row, column, record[name], dates)
                        row += 1
            workbook.close()
        finally:
            sheet_.row_data_fh.close()  # an open file stays on Windows


def _write_parquet(
    file: IO[bytes], header: list[str], blocks: Iterator[pa.Table], sheet: str, created: datetime
) -> None:
    """One row group per block, zstd, the columns' own types. With no series, the header as text columns."""
    del sheet, created  # a Parquet file has neither (its metadata names no time, so the bytes repeat)
    writer: pq.ParquetWriter | None = None
    for block in blocks:
        table = block.select(header)
        if writer is None:
            writer = pq.ParquetWriter(file, table.schema, compression="zstd")
        writer.write_table(table, row_group_size=max(table.num_rows, 1))
    if writer is None:
        empty = pa.schema([pa.field(name, pa.string()) for name in header])
        pq.write_table(empty.empty_table(), file, compression="zstd")
    else:
        writer.close()


_WRITERS: dict[domain.ExportFormat, Callable[[IO[bytes], list[str], Iterator[pa.Table], str, datetime], None]] = {
    domain.ExportFormat.CSV: _write_csv,
    domain.ExportFormat.XLSX: _write_xlsx,
    domain.ExportFormat.PARQUET: _write_parquet,
}


def _write_cell(sheet: Any, row: int, column: int, value: object, dates: Any) -> None:  # noqa: ANN401
    """A cell as the data it is: text is never a formula or a link, a number never text."""
    if value is None:
        return
    if isinstance(value, bool):
        sheet.write_boolean(row, column, value)
    elif isinstance(value, int | float):
        sheet.write_number(row, column, value)
    elif isinstance(value, date):
        sheet.write_datetime(row, column, datetime(value.year, value.month, value.day), dates)
    else:
        sheet.write_string(row, column, str(value))


def _digest(file: IO[bytes]) -> tuple[int, str]:
    file.seek(0)
    digest, size = hashlib.sha256(), 0
    for piece in iter(lambda: file.read(1 << 20), b""):
        digest.update(piece)
        size += len(piece)
    return size, digest.hexdigest()
