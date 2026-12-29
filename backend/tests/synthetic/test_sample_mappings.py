"""The sample's files (issue #49) against the mappings that a load saves for them, without a database."""

from datetime import date
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.canonical.validation import validate
from horizon.modules.ingestion.domain.mapping import check_mapping
from horizon.modules.trials.application.sample import mapping_of
from horizon.modules.trials.domain.sample import DATASETS, file_name
from horizon.synthetic import resolve, write_dataset


@pytest.fixture(scope="module")
def files(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("sample")
    write_dataset(resolve("sample", series=40, until=date(2026, 12, 28)), out)
    return out / "canonical"


@pytest.mark.parametrize("dataset", DATASETS)
def test_every_file_fits_its_mapping_and_its_contract(files: Path, dataset: str) -> None:
    table = pq.read_table(files / file_name(dataset))
    mapping = mapping_of(dataset, table.column_names)
    check_mapping(mapping, table.column_names)
    assert set(mapping.columns) == set(table.column_names), "no column is left out"
    report = validate(table, CONTRACTS[dataset], mapping.grain)
    assert report.ok, report
