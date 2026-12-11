"""Mapping a tenant's file onto a canonical dataset: header signatures, mapping checks and type conversion."""

from datetime import date

import pyarrow as pa
import pytest

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.canonical.validation import arrow_schema
from horizon.modules.ingestion.domain.conform import conform
from horizon.modules.ingestion.domain.errors import ConformFailed, InvalidHeader, InvalidMapping
from horizon.modules.ingestion.domain.mapping import (
    ColumnMapping,
    MappingOptions,
    check_mapping,
    header_signature,
    normalise_header,
)

DEMAND = CONTRACTS["demand_history"]
SD2 = ("D2_FILIAL", "D2_COD", "D2_EMISSAO", "D2_QUANT", "D2_TOTAL")


def sd2_mapping(**options: str) -> ColumnMapping:
    return ColumnMapping(
        dataset="demand_history",
        columns={
            "location_code": "D2_FILIAL",
            "item_code": "D2_COD",
            "period_start": "D2_EMISSAO",
            "quantity": "D2_QUANT",
            "value": "D2_TOTAL",
        },
        constants={"observation_state": "observed"},
        options=MappingOptions(**options),
    )


def strings(rows: list[tuple[str | None, ...]], header: tuple[str, ...] = SD2) -> pa.Table:
    return pa.table({name: pa.array([row[i] for row in rows], pa.string()) for i, name in enumerate(header)})


def test_the_header_signature_ignores_order_case_and_padding() -> None:
    assert header_signature(("D2_COD", "D2_QUANT")) == header_signature((" d2_quant", "D2_COD "))
    assert header_signature(("D2_COD", "D2_QUANT")) != header_signature(("D2_COD", "D2_QUANT", "D2_TOTAL"))


@pytest.mark.parametrize(
    ("header", "problem"),
    [(("a", ""), "empty"), (("a", "A "), "twice"), ((), "no columns"), (("x" * 129,), "long")],
)
def test_a_header_needs_named_distinct_columns(header: tuple[str, ...], problem: str) -> None:
    with pytest.raises(InvalidHeader, match=problem):
        normalise_header(header)


def test_a_header_is_trimmed() -> None:
    assert normalise_header((" a", "b ")) == ("a", "b")


def test_a_complete_mapping_passes() -> None:
    check_mapping(sd2_mapping(), SD2)


def variant(**change: object) -> ColumnMapping:
    base = sd2_mapping()
    fields: dict[str, object] = {
        "dataset": base.dataset,
        "columns": base.columns,
        "constants": base.constants,
        "options": base.options,
    }
    return ColumnMapping(**(fields | change))  # type: ignore[arg-type]


BASE_COLUMNS = dict(sd2_mapping().columns)


@pytest.mark.parametrize(
    ("mapping", "problem"),
    [
        (variant(dataset="sales"), "unknown dataset"),
        (variant(columns=BASE_COLUMNS | {"colour": "D2_COD"}), "colour"),
        (variant(columns=BASE_COLUMNS | {"item_code": "NOPE"}), "NOPE"),
        (variant(columns={k: v for k, v in BASE_COLUMNS.items() if k != "period_start"}), "period_start"),
        (variant(constants={}), "observation_state"),
        (variant(constants={"observation_state": "observed", "quantity": "1"}), "both"),
    ],
)
def test_a_mapping_must_fit_the_contract_and_the_header(mapping: ColumnMapping, problem: str) -> None:
    with pytest.raises(InvalidMapping, match=problem):
        check_mapping(mapping, SD2)


@pytest.mark.parametrize("options", [{"decimal_separator": ";"}, {"date_format": "dd/mm/yyyy"}, {"date_format": ""}])
def test_options_are_checked(options: dict[str, str]) -> None:
    with pytest.raises(InvalidMapping):
        MappingOptions(**options)


def test_a_protheus_extract_conforms_to_demand_history() -> None:
    table = strings([("01", "SKU1", "20260105", "3", "10.5"), ("02", " SKU2 ", "20260112", "0", "")])

    result = conform(table, sd2_mapping(date_format="%Y%m%d"), DEMAND)

    assert result.schema.equals(arrow_schema(DEMAND), check_metadata=True)
    assert result.column("period_start").to_pylist() == [date(2026, 1, 5), date(2026, 1, 12)]
    assert result.column("item_code").to_pylist() == ["SKU1", "SKU2"]  # trimmed
    assert result.column("quantity").to_pylist() == [3.0, 0.0]
    assert result.column("value").to_pylist() == [10.5, None]  # empty is missing, never zero
    assert result.column("observation_state").to_pylist() == ["observed", "observed"]
    assert result.column("customer_code").null_count == 2  # not mapped


def test_brazilian_numbers_and_dates_conform() -> None:
    table = strings([("01", "A", "05/01/2026", "1.234", "1.234,56"), ("01", "B", "12/01/2026", "-2", "0,5")])

    result = conform(table, sd2_mapping(date_format="%d/%m/%Y", decimal_separator=","), DEMAND)

    assert result.column("period_start").to_pylist() == [date(2026, 1, 5), date(2026, 1, 12)]
    assert result.column("quantity").to_pylist() == [1234.0, -2.0]
    assert result.column("value").to_pylist() == [1234.56, 0.5]


def test_a_comma_is_not_read_as_a_thousands_separator_by_mistake() -> None:
    table = strings([("01", "A", "2026-01-05", "1,5", "1,234.5")])

    with pytest.raises(ConformFailed) as failed:
        conform(table, sd2_mapping(), DEMAND)

    assert [(p.rule, p.column, p.rows) for p in failed.value.problems] == [("type", "quantity", 1)]


def test_values_that_do_not_fit_are_counted_without_their_contents() -> None:
    table = strings(
        [
            ("01", "A", "2026-01-05", "3", "1"),
            ("01", "B", "2026-13-40", "x", "1"),
            ("01", "C", None, "4", "1"),
        ]
    )

    with pytest.raises(ConformFailed) as failed:
        conform(table, sd2_mapping(), DEMAND)

    problems = {(p.rule, p.column): (p.rows, p.first_rows) for p in failed.value.problems}
    assert problems == {
        ("type", "period_start"): (1, (1,)),
        ("required", "period_start"): (1, (2,)),
        ("type", "quantity"): (1, (1,)),
    }
    assert "2026-13-40" not in str(failed.value) and "x" not in failed.value.summary()


def test_integer_columns_take_whole_numbers_only() -> None:
    levels = CONTRACTS["hierarchy_levels"]
    header = ("hierarchy", "level", "level_name")
    mapping = ColumnMapping(
        dataset="hierarchy_levels", columns={name: name for name in header}, constants={}, options=MappingOptions()
    )

    with pytest.raises(ConformFailed) as failed:
        conform(strings([("product", "2", "Family"), ("product", "2,5", "Group")], header), mapping, levels)

    assert [(p.rule, p.column, p.first_rows) for p in failed.value.problems] == [("type", "level", (1,))]
