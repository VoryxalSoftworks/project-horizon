"""The synthetic dataset is in the canonical format: its schemas are the v1 contracts and every file passes
the canonical validator at its declared grain."""

from pathlib import Path

import pyarrow.parquet as pq
import pytest

from horizon.core.canonical.contracts import CONTRACTS, Grain
from horizon.core.canonical.validation import arrow_schema, validate
from horizon.synthetic.canonical import DEMAND_SCHEMA, GRAIN, INVENTORY_GRAIN, INVENTORY_SCHEMA, MASTER_SCHEMAS
from horizon.synthetic.output import CANONICAL_MASTER

SCHEMAS = {**MASTER_SCHEMAS, "demand_history": DEMAND_SCHEMA, "inventory_snapshot": INVENTORY_SCHEMA}


@pytest.mark.parametrize("name", sorted(SCHEMAS))
def test_the_generator_writes_the_contract_schema(name: str) -> None:
    assert SCHEMAS[name].equals(arrow_schema(CONTRACTS[name]), check_metadata=True)


def test_every_master_file_passes_its_contract(tiny: Path) -> None:
    for name in CANONICAL_MASTER:
        report = validate(pq.read_table(tiny / f"canonical/{name}.parquet"), CONTRACTS[name])
        assert report.ok, (name, report.violations)


def test_the_facts_pass_at_their_declared_grain(tiny: Path) -> None:
    demand = Grain(frozenset(GRAIN) - {"period_start"}, "week")
    inventory = Grain(frozenset(INVENTORY_GRAIN) - {"snapshot_date"}, "week")
    for name, grain in (("demand_history", demand), ("inventory_snapshot", inventory)):
        table = pq.read_table(tiny / f"canonical/{name}.parquet")
        assert table.schema.metadata[b"horizon.contract"] == name.encode()
        report = validate(table, CONTRACTS[name], grain)
        assert report.ok, (name, report.violations)
