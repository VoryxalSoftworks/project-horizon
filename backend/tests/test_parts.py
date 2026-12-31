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


def test_an_old_table_is_said(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    conftest = the_conftest(request)
    times = {"test_same.py": 200, "test_twice.py": 100, "test_slow_runner.py": 300}
    taken = {"test_same.py": 210.0, "test_twice.py": 200.0, "test_slow_runner.py": 420.0, "test_new.py": 90.0}
    assert conftest.slower_than_known(taken, times) == {"test_twice.py": (200.0, 100), "test_new.py": (90.0, 10.0)}

    said: list[str] = []
    report = pytest.TestReport("tests/a/test_new.py::test_b", ("", 0, ""), {}, "passed", None, "call", duration=90)
    terminal = SimpleNamespace(stats={"passed": [report], "warnings": ["other"]}, write_line=said.append)
    config = SimpleNamespace(rootpath=Path(), getoption=lambda _: "1/5")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    conftest.pytest_terminal_summary(terminal, config)
    assert said == []
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    conftest.pytest_terminal_summary(terminal, config)
    assert len(said) == 1 and said[0].startswith("::warning ") and "test_new.py took 90 s" in said[0]


def test_a_new_file_says_its_own_time_until_the_table_has_it(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    new, listed, short = (tmp_path / name for name in ("test_new.py", "test_plan_locks.py", "test_short.py"))
    new.write_text('"""A test."""\n# ci: about 75 s\n', encoding="utf-8")
    listed.write_text("# ci: about 1 s\n", encoding="utf-8")
    short.write_text("", encoding="utf-8")
    times = the_conftest(request).known_times([new, listed, short])
    assert times["test_new.py"] == 75
    assert times["test_plan_locks.py"] > 1  # the table was measured
    assert "test_short.py" not in times
