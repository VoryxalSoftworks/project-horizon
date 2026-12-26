"""The pure parts of the forecast run exports (issue #151): reuse, failure codes, alignment and safe cells."""

from __future__ import annotations

import io
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
import pytest
from python_calamine import CalamineWorkbook
from temporalio.exceptions import ActivityError, ApplicationError, RetryState

from horizon.ml.panel import MISSING, OBSERVED, Panel, complete_periods, periods_after
from horizon.modules.forecasting.application.export_files import (
    ForecastShape,
    _used_quantity,
    _write_csv,
    _write_parquet,
    _write_xlsx,
)
from horizon.modules.forecasting.domain import exports as domain
from horizon.modules.forecasting.domain.errors import RunInputsChanged
from horizon.modules.forecasting.workflows import export as workflow

NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)
PERIODS = complete_periods("week", date(2026, 12, 1), 3)
AHEAD = periods_after("week", PERIODS[-1], 2)
FUTURE: list[date] = AHEAD.tolist()
DAYS: list[date] = PERIODS.tolist()


def export(
    status: domain.ExportStatus, *, age: timedelta = timedelta(hours=1), code: str | None = None
) -> domain.ExportRecord:
    created = NOW - age
    ready = status is domain.ExportStatus.READY
    return domain.ExportRecord(
        id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        kind=domain.ExportKind.FORECAST,
        format=domain.ExportFormat.XLSX,
        status=status,
        rows=1 if ready else None,
        bytes=1 if ready else None,
        sha256="0" * 64 if ready else None,
        error_code=code,
        created_at=created,
        finished_at=None if status is domain.ExportStatus.QUEUED else created,
        expires_at=created + domain.EXPORT_TTL,
    )


def test_a_ready_or_queued_export_is_reused_until_a_day_before_it_expires() -> None:
    assert export(domain.ExportStatus.READY).reusable(NOW)
    assert export(domain.ExportStatus.QUEUED).reusable(NOW)
    assert not export(domain.ExportStatus.READY, age=timedelta(days=6, minutes=1)).reusable(NOW)


def test_a_queued_export_whose_workflow_ended_is_not_reused() -> None:
    assert not export(domain.ExportStatus.QUEUED, age=domain.QUEUED_AT_MOST).reusable(NOW)
    assert workflow.EXPORT_BUDGET <= domain.QUEUED_AT_MOST  # never while its workflow may still finish it


def test_only_a_failure_that_asking_again_repeats_is_reused() -> None:
    assert export(domain.ExportStatus.FAILED, code="export_too_large").reusable(NOW)
    assert not export(domain.ExportStatus.FAILED, code="export_failed").reusable(NOW)
    assert not export(domain.ExportStatus.FAILED, code="run_inputs_changed").reusable(NOW)


def failed_with(cause: BaseException) -> ActivityError:
    error = ActivityError(
        "failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="w",
        activity_type=workflow.MAKE,
        activity_id="1",
        retry_state=RetryState.NON_RETRYABLE_FAILURE,
    )
    error.__cause__ = cause
    return error


def test_an_export_fails_with_the_modules_code_and_nothing_else() -> None:
    assert workflow.failure_code(failed_with(ApplicationError("x", type="export_too_large", non_retryable=True))) == (
        "export_too_large"
    )
    assert workflow.failure_code(failed_with(ApplicationError("x", type="ArrowInvalid"))) == workflow.FAILED
    assert workflow.failure_code(failed_with(ApplicationError("x", type="ClientError", non_retryable=True))) == (
        workflow.FAILED
    )
    assert workflow.failure_code(failed_with(ApplicationError("x", type="run_inputs_changed"))) == workflow.FAILED
    assert workflow.failure_code(failed_with(RuntimeError("timeout"))) == workflow.FAILED


def panel(codes: list[str]) -> Panel:
    count = len(codes)
    quantity = np.arange(count * len(PERIODS), dtype=np.float64).reshape(count, len(PERIODS))
    state = np.full(quantity.shape, OBSERVED, dtype=np.int8)
    if count:
        quantity[0, 0], state[0, 0] = np.nan, MISSING
    return Panel(pa.table({"item_code": pa.array(codes, pa.string())}), "week", PERIODS, quantity, state)


def forecast_of(codes: list[str], values: list[float] | None = None) -> pa.Table:
    rows = [(code, day) for code in codes for day in FUTURE]
    points = values if values is not None else [float(n) for n in range(len(rows))]
    return pa.table(
        {
            "item_code": pa.array([code for code, _ in rows], pa.string()),
            "period_start": pa.array([day for _, day in rows], pa.date32()),
            "forecast": pa.array(points, pa.float64()),
            "p10": pa.array(points, pa.float64()),
            "p90": pa.array(points, pa.float64()),
        }
    )


def selection_of(codes: list[str]) -> pa.Table:
    return pa.table(
        {
            "item_code": pa.array(codes, pa.string()),
            "model": pa.array(["ets"] * len(codes), pa.string()),
            "demand_class": pa.array(["smooth"] * len(codes), pa.string()),
            "value_class": pa.array(["a"] * len(codes), pa.string()),
        }
    )


def test_a_forecast_in_the_panels_order_lines_up() -> None:
    history = panel(["A", "B"])
    shape = ForecastShape.of(["item_code"], 2, forecast_of([]).column_names)

    block = shape.block(history, history.quantity, forecast_of(["A", "B"]), selection_of(["A", "B"]), AHEAD)

    assert block.select(shape.header).num_rows == 2 * (len(DAYS) + 2)
    assert shape.quantiles == ["p10", "p90"]
    assert shape.header[-3:] == ["model", "demand_class", "value_class"]


@pytest.mark.parametrize(
    "forecast",
    [
        forecast_of(["B", "A"]),  # another order
        forecast_of(["A", "B"]).take([0, 2, 1, 3]),  # interleaved
        forecast_of(["A", "B"]).take([1, 0, 2, 3]),  # the periods of a series swapped
        forecast_of([]),  # none
        forecast_of(["A", "B"]).slice(0, 3),  # a row short
    ],
)
def test_a_forecast_that_does_not_line_up_with_the_panel_is_refused(forecast: pa.Table) -> None:
    history = panel(["A", "B"])
    shape = ForecastShape.of(["item_code"], 2, forecast.column_names)

    with pytest.raises(RunInputsChanged):
        shape.block(history, history.quantity, forecast, selection_of(["A", "B"]), AHEAD)


def test_corrections_replace_the_history_the_run_cleansed_and_nothing_else() -> None:
    history = panel(["A", "B"])
    corrections = pa.table(
        {
            "item_code": ["B", "B", "Z"],
            "period_start": pa.array([DAYS[1], date(2020, 1, 6), DAYS[0]], pa.date32()),
            "corrected_quantity": [99.0, 1.0, 2.0],
        }
    )

    used = _used_quantity(history, corrections)

    expected = history.quantity.copy()
    expected[1, 1] = 99.0  # outside the window and unknown series: left out
    np.testing.assert_array_equal(used, expected)
    assert np.isnan(history.quantity[0, 0])  # the panel itself is untouched


def written(writer: object, table: pa.Table) -> bytes:
    file = io.BytesIO()
    writer(file, table.column_names, iter([table]), "forecast", NOW)  # type: ignore[operator]
    return file.getvalue()


def test_a_csv_shows_a_formula_as_text_and_leaves_other_text_alone() -> None:
    table = pa.table({"item_code": ['=HYPERLINK("x")', "+1", "-A", "@SUM(1)", "\tA", "A-1", None], "n": [1] * 7})

    rows = pacsv.read_csv(io.BytesIO(written(_write_csv, table))).column("item_code").to_pylist()

    assert rows == ['\'=HYPERLINK("x")', "'+1", "'-A", "'@SUM(1)", "'\tA", "A-1", ""]  # an empty cell reads as ""


def test_an_xlsx_holds_text_as_text_and_numbers_as_numbers() -> None:
    FIRST = FUTURE[0]  # noqa: N806
    table = pa.table({"item_code": ["=1+1", "http://x", "007"], "forecast": [1.5, None, 3.0], "day": [FUTURE[0]] * 3})

    sheet = CalamineWorkbook.from_filelike(io.BytesIO(written(_write_xlsx, table))).get_sheet_by_index(0)

    assert sheet.to_python() == [
        ["item_code", "forecast", "day"],
        ["=1+1", 1.5, FIRST],
        ["http://x", "", FIRST],
        ["007", 3.0, FIRST],
    ]


def test_an_infinite_forecast_is_an_empty_cell() -> None:
    history = panel(["A"])
    forecast = forecast_of(["A"], [np.inf, -np.inf])
    shape = ForecastShape.of(["item_code"], 2, forecast.column_names)

    block = shape.block(history, history.quantity, forecast, selection_of(["A"]), AHEAD)

    assert block.column("forecast").to_pylist()[-2:] == [None, None]
    assert len(written(_write_xlsx, block)) > 0  # a worksheet takes it


def test_with_no_series_each_format_is_its_header() -> None:
    header = ["item_code", "forecast"]
    for writer in (_write_csv, _write_xlsx, _write_parquet):
        file = io.BytesIO()
        writer(file, header, iter([]), "forecast", NOW)
        if writer is _write_csv:
            assert file.getvalue() == b'"item_code","forecast"\n'
        elif writer is _write_xlsx:
            assert CalamineWorkbook.from_filelike(io.BytesIO(file.getvalue())).get_sheet_by_index(0).to_python() == [
                header
            ]
        else:
            empty = pq.read_table(io.BytesIO(file.getvalue()))
            assert (empty.column_names, empty.num_rows) == (header, 0)


def test_a_parquet_export_keeps_the_columns_typed() -> None:
    table = pa.table(
        {
            "item_code": ["=1+1", "007", None],
            "period_start": pa.array([FUTURE[0]] * 3, pa.date32()),
            "forecast": [1.5, None, 3.0],
            "series": pa.array([1, 2, 3], pa.int64()),
            "decision_lag": [True, False, None],
        }
    )

    back = pq.read_table(io.BytesIO(written(_write_parquet, table)))

    assert back.schema.remove_metadata() == table.schema
    # Data for tools that read types: text as written (no spreadsheet runs it), numbers and dates as such.
    assert back.to_pylist() == table.to_pylist()


def test_parquet_writes_one_row_group_per_block() -> None:
    table = pa.table({"item_code": ["A", "B", "C"], "forecast": [1.0, 2.0, 3.0]})
    file = io.BytesIO()

    _write_parquet(file, table.column_names, iter([table.slice(0, 2), table.slice(2, 1)]), "forecast", NOW)

    metadata = pq.read_metadata(io.BytesIO(file.getvalue()))
    assert (metadata.num_row_groups, metadata.num_rows) == (2, 3)
    assert metadata.row_group(0).column(0).compression == "ZSTD"


def test_a_parquet_export_is_named_and_served_as_parquet() -> None:
    record = replace(export(domain.ExportStatus.READY), format=domain.ExportFormat.PARQUET)

    assert record.filename == f"forecast-{record.run_id}.parquet"
    assert domain.CONTENT_TYPES[domain.ExportFormat.PARQUET] == "application/vnd.apache.parquet"
