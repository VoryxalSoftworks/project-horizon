from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv

from horizon.synthetic.demand import STATES

EXTRACT_STATES = ("observed", "recorded_zero", "censored")
ENTITIES = {"SB1": "B1_", "SM0": "M0_", "SA1": "A1_", "SD2": "D2_", "SB2": "B2_"}


def _sales(tiny: Path) -> pa.Table:
    types = {"D2_EMISSAO": pa.string(), "D2_LOJA": pa.string()}
    return pacsv.read_csv(tiny / "erp/SD2.csv", convert_options=pacsv.ConvertOptions(column_types=types))


def _truth_keys(truth: pa.Table, states: tuple[str, ...]) -> set[tuple[str, ...]]:
    rows = truth.filter(pc.is_in(truth["truth_state"], pa.array(states)))
    return {
        (
            r["location_code"],
            r["item_code"],
            r["customer_code"],
            r["channel_code"],
            r["period_start"].strftime("%Y%m%d"),
        )
        for r in rows.to_pylist()
    }


def _sales_keys(sales: pa.Table) -> set[tuple[str, ...]]:
    return {(r["D2_FILIAL"], r["D2_COD"], r["D2_CLIENTE"], r["D2_XCANAL"], r["D2_EMISSAO"]) for r in sales.to_pylist()}


def test_one_file_per_entity_with_erp_columns(tiny: Path) -> None:
    assert sorted(p.stem for p in (tiny / "erp").iterdir()) == sorted(ENTITIES)
    for entity, prefix in ENTITIES.items():
        header = (tiny / f"erp/{entity}.csv").read_text(encoding="utf-8").splitlines()[0]
        assert all(column.strip('"').startswith(prefix) for column in header.split(",")), entity


def test_missing_periods_have_no_row(tiny: Path, truth: pa.Table) -> None:
    sales_keys = _sales_keys(_sales(tiny))
    assert len(sales_keys) == _sales(tiny).num_rows
    assert sales_keys == _truth_keys(truth, EXTRACT_STATES)
    assert not sales_keys & _truth_keys(truth, ("missing", "inactive"))
    assert _truth_keys(truth, ("missing",))


def test_recorded_zeros_have_a_zero_row(tiny: Path, truth: pa.Table) -> None:
    sales = _sales(tiny)
    zero_keys = _sales_keys(sales.filter(pc.equal(sales["D2_QUANT"], 0)))
    recorded_zero = _truth_keys(truth, ("recorded_zero",))
    assert recorded_zero
    assert recorded_zero <= zero_keys


def test_truth_file_marks_every_series_period(tiny: Path, truth: pa.Table) -> None:
    manifest_rows = 200 * 104
    assert truth.num_rows == manifest_rows
    keys = {
        (r["item_code"], r["location_code"], r["customer_code"], r["channel_code"], r["period_start"])
        for r in truth.select(
            ["item_code", "location_code", "customer_code", "channel_code", "period_start"]
        ).to_pylist()
    }
    assert len(keys) == manifest_rows
    assert set(truth["truth_state"].to_pylist()) == set(STATES)
