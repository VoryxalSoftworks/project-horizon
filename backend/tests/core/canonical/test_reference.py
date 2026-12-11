"""docs/03-engineering/canonical-contracts.md lists exactly the columns the code defines."""

import re
from pathlib import Path

from horizon.core.canonical.contracts import CONTRACTS

PAGE = Path(__file__).resolve().parents[4] / "docs/03-engineering/canonical-contracts.md"


def documented() -> dict[str, dict[str, tuple[str, bool]]]:
    datasets: dict[str, dict[str, tuple[str, bool]]] = {}
    current: dict[str, tuple[str, bool]] | None = None
    for line in PAGE.read_text(encoding="utf-8").splitlines():
        heading = re.fullmatch(r"### `(\w+)` v(\d+)", line)
        if heading:
            current = datasets.setdefault(f"{heading[1]}@{heading[2]}", {})
            continue
        row = re.fullmatch(r"\| `(\w+)` \| (\w+) \| (yes|no) \|.*", line)
        if row and current is not None:
            current[row[1]] = (row[2], row[3] == "yes")
    return datasets


def test_the_reference_page_matches_the_contracts() -> None:
    expected = {
        f"{c.name}@{c.version}": {col.name: (col.type, col.required) for col in c.columns} for c in CONTRACTS.values()
    }
    assert documented() == expected
