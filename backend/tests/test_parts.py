"""`--part I/N` of conftest.py, with which CI splits the integration tests over jobs (issue #483)."""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


def the_conftest(request: pytest.FixtureRequest) -> ModuleType:
    conftest = request.config.pluginmanager.get_plugin(str(Path(__file__).with_name("conftest.py")))
    assert isinstance(conftest, ModuleType)
    return conftest


@pytest.mark.parametrize("files", [0, 1, 2, 7, 60])
@pytest.mark.parametrize("parts", [1, 2, 3, 4, 5])
def test_every_file_is_in_exactly_one_part(request: pytest.FixtureRequest, files: int, parts: int) -> None:
    conftest = the_conftest(request)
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


def test_a_file_without_a_time_is_shared_too(request: pytest.FixtureRequest) -> None:
    files = [Path(f"test_{file}.py") for file in range(9)]
    shares = the_conftest(request).share_files(files, 4, {"test_3.py": 200, "test_gone.py": 500})
    assert sorted(file for share in shares for file in share) == files
    assert [Path("test_3.py")] in shares, "the others are short, and go to the other parts"


def test_parts_take_about_the_same_time(request: pytest.FixtureRequest) -> None:
    conftest = the_conftest(request)
    times = json.loads(conftest.TIMES.read_text(encoding="utf-8"))
    shares = conftest.share_files([Path(name) for name in times], 5, times)
    assert shares == conftest.share_files([Path(name) for name in reversed(times)], 5, times), "each job finds the same"
    seconds = [sum(times[file.name] for file in share) for share in shares]
    assert max(seconds) - min(seconds) <= 0.1 * max(seconds)
    assert all(
        [times[file.name] for file in share] == sorted((times[f.name] for f in share), reverse=True) for share in shares
    )


def test_every_time_is_of_a_file_that_exists(request: pytest.FixtureRequest) -> None:
    conftest = the_conftest(request)
    known = {file.name for file in conftest.TIMES.parent.rglob("test_*.py")}
    assert set(json.loads(conftest.TIMES.read_text(encoding="utf-8"))) <= known
