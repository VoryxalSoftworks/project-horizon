"""`--part I/N` of conftest.py, with which CI splits the integration tests over jobs (issue #483)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("files", [0, 1, 2, 7, 60])
@pytest.mark.parametrize("parts", [1, 2, 3, 4])
def test_every_file_is_in_exactly_one_part(request: pytest.FixtureRequest, files: int, parts: int) -> None:
    conftest = request.config.pluginmanager.get_plugin(str(Path(__file__).with_name("conftest.py")))
    assert conftest is not None
    items = [SimpleNamespace(path=Path(f"test_{file}.py"), test=test) for file in range(files) for test in "ab"]
    kept = []
    for part in range(1, parts + 1):
        config = SimpleNamespace(
            getoption=lambda _, part=part: f"{part}/{parts}",
            hook=SimpleNamespace(pytest_deselected=lambda items: None),
        )
        mine = list(items)
        conftest.pytest_collection_modifyitems(config, mine)
        kept += mine

    assert sorted((str(item.path), item.test) for item in kept) == sorted((str(i.path), i.test) for i in items)
