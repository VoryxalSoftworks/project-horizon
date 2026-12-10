"""One tiny dataset shared by the read-only tests of the generator."""

from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from horizon.synthetic import resolve, write_dataset


@pytest.fixture(scope="session")
def tiny(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("tiny")
    write_dataset(resolve("tiny"), out)
    return out


@pytest.fixture(scope="session")
def truth(tiny: Path) -> pa.Table:
    return pq.read_table(tiny / "truth/truth.parquet")
