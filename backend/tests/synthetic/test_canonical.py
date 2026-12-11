import csv
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from horizon.synthetic.canonical import GRAIN
from horizon.synthetic.output import CANONICAL_MASTER

FORMULA_START = ("=", "+", "-", "@")


def test_csv_and_parquet_hold_the_same_rows(tiny: Path) -> None:
    for name in (*CANONICAL_MASTER, "demand_history", "inventory_snapshot"):
        parquet = pq.read_table(tiny / f"canonical/{name}.parquet")
        options = pacsv.ConvertOptions(
            column_types=parquet.schema, strings_can_be_null=True, quoted_strings_can_be_null=False
        )
        from_csv = pacsv.read_csv(tiny / f"canonical/{name}.csv", convert_options=options)
        assert from_csv.to_pylist() == parquet.to_pylist(), name  # CSV has no nullability or metadata


def test_rows_are_unique_at_the_declared_grain(tiny: Path) -> None:
    demand = pq.read_table(tiny / "canonical/demand_history.parquet")
    counts = demand.group_by(list(GRAIN)).aggregate([([], "count_all")])
    assert counts.num_rows == demand.num_rows


def test_observation_state_is_observed_or_censored(tiny: Path) -> None:
    demand = pq.read_table(tiny / "canonical/demand_history.parquet")
    assert set(demand["observation_state"].to_pylist()) == {"observed", "censored"}
    assert demand["quantity"].null_count == 0
    assert pc.min(demand["quantity"]).as_py() == 0  # recorded zeros are rows, not gaps


def test_missing_and_inactive_periods_have_no_row(tiny: Path, truth: pa.Table) -> None:
    demand = pq.read_table(tiny / "canonical/demand_history.parquet")
    keys = ["period_start", "item_code", "location_code", "customer_code", "channel_code"]
    recorded = truth.filter(pc.is_in(truth["truth_state"], pa.array(["observed", "recorded_zero", "censored"])))
    assert demand.num_rows == recorded.num_rows
    rows = {tuple(r.values()) for r in demand.select(keys).to_pylist()}
    assert rows == {tuple(r.values()) for r in recorded.select(keys).to_pylist()}


def test_no_text_cell_starts_with_a_formula_character(tiny: Path) -> None:
    files = sorted((tiny / "canonical").glob("*.csv")) + sorted((tiny / "erp").glob("*.csv"))
    assert files
    for path in files:
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.reader(handle):
                bad = [cell for cell in row if cell.startswith(FORMULA_START)]
                assert not bad, (path.name, bad)
