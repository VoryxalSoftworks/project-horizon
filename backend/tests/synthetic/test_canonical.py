import csv
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from horizon.synthetic.canonical import GRAIN
from horizon.synthetic.output import CANONICAL_MASTER

FORMULA_START = ("=", "+", "-", "@")


def test_csv_and_parquet_hold_the_same_rows(tiny: Path) -> None:
    for name in (*CANONICAL_MASTER, "demand_history"):
        parquet = pq.read_table(tiny / f"canonical/{name}.parquet")
        options = pacsv.ConvertOptions(
            column_types=parquet.schema, strings_can_be_null=True, quoted_strings_can_be_null=False
        )
        assert pacsv.read_csv(tiny / f"canonical/{name}.csv", convert_options=options).equals(parquet), name


def test_rows_are_unique_at_the_declared_grain(tiny: Path) -> None:
    demand = pq.read_table(tiny / "canonical/demand_history.parquet")
    counts = demand.group_by(list(GRAIN)).aggregate([([], "count_all")])
    assert counts.num_rows == demand.num_rows


def test_observation_state_is_observed_missing_or_censored(tiny: Path) -> None:
    demand = pq.read_table(tiny / "canonical/demand_history.parquet")
    states = set(demand["observation_state"].to_pylist())
    assert states == {"observed", "missing", "censored"}
    missing = pc.equal(demand["observation_state"], "missing")
    assert demand.filter(missing)["quantity"].null_count == demand.filter(missing).num_rows
    assert demand.filter(pc.invert(missing))["quantity"].null_count == 0


def test_no_text_cell_starts_with_a_formula_character(tiny: Path) -> None:
    files = sorted((tiny / "canonical").glob("*.csv")) + sorted((tiny / "erp").glob("*.csv"))
    assert files
    for path in files:
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.reader(handle):
                bad = [cell for cell in row if cell.startswith(FORMULA_START)]
                assert not bad, (path.name, bad)
