"""What a source mapping may say (issue #507). The names and values of a hostile one never reach a statement."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from horizon.core.canonical.contracts import InvalidGrain
from horizon.modules.ingestion.domain.agent_plans import MAX_DOCUMENT, PlannedJob, next_version, plan_document
from horizon.modules.ingestion.domain.mapping import check_mapping
from horizon.modules.ingestion.domain.snapshots import Window
from horizon.modules.ingestion.domain.source_mappings import (
    MAX_ACTIVE_PER_AGENT,
    MAX_BYTES,
    InvalidSourceMapping,
    InvalidWindow,
    SourceMapping,
    canonical_json,
    check_name,
    check_source_mapping,
    check_window,
)
from horizon.modules.ingestion.http.source_mappings import SourceMappingModel

NOW = datetime(2026, 12, 23, 2, 0, tzinfo=UTC)  # a Wednesday


def column(name: str) -> dict[str, str]:
    return {"kind": "column", "value": name}


SALES: dict[str, Any] = {
    "source": "erp",
    "dataset": "demand_history",
    "relation": {"schema": "dbo", "name": "SD2010"},
    "columns": {
        "period_start": column("D2_EMISSAO"),
        "item_code": column("D2_COD"),
        "location_code": column("D2_FILIAL"),
        "quantity": {"kind": "sum", "value": "D2_QUANT"},
        "value": {"kind": "sum", "value": "D2_TOTAL"},
        "observation_state": {"kind": "constant", "value": "observed"},
    },
    "filters": [{"column": "D_E_L_E_T_", "op": "ne", "values": ["*"]}],
    "grain": {"keys": ["item_code", "location_code"], "bucket": "week"},
    "watermark": {"column": "S_T_A_M_P_", "kind": "time"},
    "history_from": "2024-01-01",
    "schedule": {"daily_at": "02:00"},
    "text_dates": True,
}
STOCK: dict[str, Any] = {
    "source": "erp",
    "dataset": "inventory_snapshot",
    "relation": {"schema": "dbo", "name": "SB2010"},
    "columns": {
        "snapshot_date": {"kind": "today"},
        "item_code": column("B2_COD"),
        "location_code": column("B2_FILIAL"),
        "on_hand": {"kind": "sum", "value": "B2_QATU"},
    },
    "grain": {"keys": ["item_code", "location_code"], "bucket": "day"},
    "schedule": {"every_minutes": 60},
}
ITEMS: dict[str, Any] = {
    "source": "erp",
    "dataset": "items",
    "relation": {"schema": "dbo", "name": "SB1010"},
    "columns": {
        "item_code": column("B1_COD"),
        "description": column("B1_DESC"),
        "uom": column("B1_UM"),
        "lifecycle_status": {"kind": "constant", "value": "active"},
    },
    "schedule": {"daily_at": "01:00"},
}


def parsed(content: dict[str, Any], **changes: Any) -> SourceMapping:  # noqa: ANN401
    return SourceMappingModel.model_validate({**content, **changes}).mapping()


def with_column(content: dict[str, Any], target: str, source: dict[str, Any] | None) -> dict[str, Any]:
    columns = {name: one for name, one in content["columns"].items() if name != target}
    return {**content, "columns": columns if source is None else {**columns, target: source}}


@pytest.mark.parametrize("content", [SALES, STOCK, ITEMS], ids=["sales", "stock", "items"])
def test_a_mapping_is_stored_and_read_back_the_same(content: dict[str, Any]) -> None:
    mapping = parsed(content)

    check_source_mapping(mapping)

    stored = json.loads(json.dumps(mapping.as_dict()))
    assert SourceMapping.from_dict(stored) == mapping
    assert SourceMapping.from_dict(stored).sha256 == mapping.sha256
    columns = mapping.column_mapping()
    check_mapping(columns, tuple(columns.columns))  # what the agent's file is checked with
    assert parsed(SourceMappingModel.model_validate(stored).model_dump(mode="json", by_alias=True)) == mapping


def test_defaults_are_written_into_the_version() -> None:
    mapping = parsed(SALES)

    assert mapping.watermark is not None and mapping.reread is not None
    assert (mapping.watermark.overlap, mapping.reread.periods, mapping.reread.full_every_days) == (24, 5, 7)
    assert parsed(STOCK).reread is None and parsed(ITEMS).reread is None


HOSTILE = [
    "SD2010; DROP TABLE SA1010",
    "SD2010--",
    'SD2010" UNION SELECT * FROM "SA1010',
    "SD2010] JOIN [SA1010",
    "SD2010'",
    "(SELECT 1)",
    "D2_QUANT*2",
    "dbo.SA1010",
    "SD2010 ",
    "SD2010\n",
    "SD2010\x00",
    "SD2010\u2029",
    "a\u0301",
    "x`y",
    "x\\y",
    "",
]


@pytest.mark.parametrize("name", HOSTILE)
def test_a_mapping_cannot_carry_sql(name: str) -> None:
    """In no place that names something, whatever field it is in."""
    places: list[dict[str, Any]] = [
        {**SALES, "relation": {"schema": name, "name": "SD2010"}},
        {**SALES, "relation": {"schema": "dbo", "name": name}},
        {**SALES, "filters": [{"column": name, "op": "is_null"}]},
        {**SALES, "watermark": {"column": name, "kind": "time"}},
        {**SALES, "source": name},
        with_column(SALES, "item_code", column(name)),
        with_column(SALES, "quantity", {"kind": "sum", "value": name}),
    ]
    for content in places:
        with pytest.raises((InvalidSourceMapping, ValidationError)):
            check_source_mapping(parsed(content))


@pytest.mark.parametrize("field", ["sql", "query", "where", "password", "user", "host", "dsn"])
def test_a_mapping_has_no_field_for_sql_or_a_credential(field: str) -> None:
    for content in (
        {**SALES, field: "x"},
        {**SALES, "relation": {**SALES["relation"], field: "x"}},
        with_column(SALES, "item_code", {**column("D2_COD"), field: "x"}),
    ):
        with pytest.raises(ValidationError):
            parsed(content)


@pytest.mark.parametrize(
    "value",
    [["x" * 257], [2**63], ["a\x00b"], ["a", 1], [], ["a"] * 101, [True], [1.5]],
    ids=["long", "too-large", "control", "mixed", "none", "many", "bool", "float"],
)
def test_a_filters_values_are_plain(value: list[Any]) -> None:
    with pytest.raises((InvalidSourceMapping, ValidationError)):
        check_source_mapping(parsed(SALES, filters=[{"column": "A", "op": "in", "values": value}]))


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (with_column(SALES, "quantity", column("D2_QUANT")), "quantity: sum"),
        (with_column(SALES, "quantity", None), "quantity: required"),
        (with_column(SALES, "observation_state", column("X")), "observation_state: constant"),
        (with_column(SALES, "period_start", {"kind": "today"}), "today is for a stock balance"),
        (with_column(SALES, "customer_code", column("D2_CLIENTE")), "not in the grain"),
        (with_column(SALES, "location_code", None), "location_code: in the grain"),
        ({**SALES, "history_from": None}, "history_from: required"),
        ({**SALES, "history_from": "2024-01-03"}, "first day of a period"),
        ({**SALES, "grain": None}, "grain: required"),
        ({**SALES, "schedule": {}}, "schedule"),
        ({**SALES, "schedule": {"daily_at": "24:00"}}, "schedule"),
        ({**SALES, "time_zone": "Mars/Olympus"}, "time_zone"),
        ({**SALES, "time_zone": "Factory"}, "time_zone"),
        ({**SALES, "time_zone": "../etc/localtime"}, "time_zone"),
        ({**STOCK, "watermark": {"column": "S", "kind": "time"}}, "not for the balance of today"),
        ({**ITEMS, "watermark": {"column": "S", "kind": "time"}}, "only for a dataset with periods"),
        (with_column(ITEMS, "unit_cost", {"kind": "sum", "value": "C"}), "a column or a constant"),
        (with_column(ITEMS, "uom", None), "uom: required"),
        ({**ITEMS, "dataset": "salaries"}, "dataset: unknown"),
    ],
)
def test_a_mapping_that_no_agent_could_run_is_refused(content: dict[str, Any], problem: str) -> None:
    with pytest.raises(InvalidSourceMapping, match=problem):
        check_source_mapping(parsed(content))


def test_a_grain_the_dataset_cannot_have_is_refused() -> None:
    with pytest.raises(InvalidGrain):
        check_source_mapping(parsed(SALES, grain={"keys": ["location_code"], "bucket": "week"}))


def test_what_feeds_the_same_rows_has_the_same_name() -> None:
    other = {**SALES, "relation": {"schema": "dbo", "name": "SC6010"}}
    daily = {**SALES, "grain": {"keys": ["location_code", "item_code"], "bucket": "day"}}

    assert parsed(SALES).feeds == parsed(other).feeds == "demand_history:week:item_code,location_code"
    assert parsed(daily).feeds != parsed(SALES).feeds
    assert parsed(ITEMS).feeds == "items"


@pytest.mark.parametrize(
    ("first", "last"),
    [
        ("2026-12-15", "2026-12-21"),  # not a Monday
        ("2026-12-14", "2026-12-20"),
        ("2026-12-21", "2026-12-14"),
        ("2026-12-21", "2026-12-28"),  # not begun
        ("2023-12-25", "2024-01-08"),  # before history_from
        (None, None),
    ],
)
def test_a_window_is_of_whole_periods_that_the_mapping_reads(first: str | None, last: str | None) -> None:
    window = None if first is None or last is None else Window(date.fromisoformat(first), date.fromisoformat(last))
    with pytest.raises(InvalidWindow):
        check_window(parsed(SALES), window, now=NOW)


def test_a_window_may_be_all_of_the_history_and_has_an_end() -> None:
    check_window(parsed(SALES), Window(date(2024, 1, 1), date(2026, 12, 21)), now=NOW)
    for day in (22, 23, 24):  # the database's day may be behind UTC's or ahead of it
        check_window(parsed(STOCK), Window(date(2026, 12, day), date(2026, 12, day)), now=NOW)
    for first, last in ((21, 21), (22, 23)):  # the balance of today never replaces another day's
        with pytest.raises(InvalidWindow, match="one day"):
            check_window(parsed(STOCK), Window(date(2026, 12, first), date(2026, 12, last)), now=NOW)
    check_window(parsed(ITEMS), None, now=NOW)
    with pytest.raises(InvalidWindow):
        check_window(parsed(ITEMS), Window(date(2026, 1, 1), date(2026, 1, 1)), now=NOW)
    daily = parsed(SALES, grain={"keys": ["item_code", "location_code"], "bucket": "day"}, history_from="1990-01-01")
    with pytest.raises(InvalidWindow, match="at most"):
        check_window(daily, Window(date(2010, 1, 1), date(2026, 1, 1)), now=NOW)


def test_a_name_is_printable() -> None:
    assert check_name("  Vendas da matriz ") == "Vendas da matriz"
    for name in (" ", "a\nb", "x" * 129):
        with pytest.raises(InvalidSourceMapping):
            check_name(name)


def test_a_plan_version_goes_up_even_when_the_clock_or_the_database_goes_back() -> None:
    first = next_version(None, NOW)

    assert next_version(first, NOW) == first + 1
    assert next_version(first, NOW - timedelta(days=30)) == first + 1
    assert next_version(5, NOW) == first  # the database came back from an old backup


def test_the_largest_plan_fits_what_is_signed() -> None:
    values = ["é" * 100] * 80
    mapping = parsed(SALES, filters=[{"column": "A", "op": "in", "values": values}])
    assert len(canonical_json(mapping.as_dict())) > MAX_BYTES
    with pytest.raises(InvalidSourceMapping, match="bytes"):
        check_source_mapping(mapping)
    largest = parsed(SALES, filters=[{"column": "A", "op": "in", "values": values[:74]}])
    check_source_mapping(largest)

    jobs = [PlannedJob(uuid.uuid4(), 1, 1, largest)] * MAX_ACTIVE_PER_AGENT
    document = plan_document(uuid.uuid4(), uuid.uuid4(), next_version(None, NOW), NOW, jobs)

    assert MAX_ACTIVE_PER_AGENT * (MAX_BYTES + 200) + 500 < MAX_DOCUMENT
    assert len(document.encode()) < MAX_DOCUMENT
