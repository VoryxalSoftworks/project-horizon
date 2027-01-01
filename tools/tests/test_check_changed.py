"""`tools/check.py --changed`: only the checks that a branch's changes touch (issues #380, #411, #527 and #648)."""

from __future__ import annotations

import re
import subprocess
import sys
import threading
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import check  # noqa: E402

SRC = "backend/src/horizon/core"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    files = {
        "backend/tests/test_direct.py": "from horizon.core.schedules import run_due\n",
        "backend/tests/test_from_package.py": "from horizon.core import (\n    grants,\n    schedules,\n)\n",
        "backend/tests/test_other.py": "from horizon.core.schedules_extra import x  # horizon.core.schedules\n",
        "backend/tests/deep/test_reads.py": 'TEXT = open("canonical-contracts.md")\nfrom support_x import y\n',
        "backend/src/horizon/modules/demand/tests/test_near.py": "import horizon.core.schedules\n",
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


def test_a_module_selects_the_tests_that_import_it(repo: Path) -> None:
    assert check.touched_tests([f"{SRC}/schedules.py"], repo) == [
        "src/horizon/modules/demand/tests/test_near.py", "tests/test_direct.py", "tests/test_from_package.py"]


def test_a_test_its_helper_and_a_file_it_names_select_it(repo: Path) -> None:
    assert check.touched_tests(["backend/tests/test_other.py"], repo) == ["tests/test_other.py"]
    assert check.touched_tests(["backend/tests/deep/support_x.py"], repo) == ["tests/deep/test_reads.py"]
    assert check.touched_tests(["docs/03-engineering/canonical-contracts.md"], repo) == ["tests/deep/test_reads.py"]
    assert check.touched_tests(["backend/tests/test_deleted.py", f"{SRC}/unused.py"], repo) == []


@pytest.mark.parametrize(
    ("source", "selected"),
    [
        ("from workflow import BACKTEST\n", True),
        ("import workflow\n", True),
        ("from migrations import workflow\n", True),
        ("from tests.migrations.workflow import BACKTEST\n", True),
        ('PATH = "core/http/workflow.py"\n', True),  # loaded by its path
        ('"""Runs in test_workflow.py."""\n', False),
        ("from temporalio import workflow\n", False),
        ("from horizon.core.workflows.conventions import workflow_id\n", False),
        ("def test_a_workflow_ends() -> None: ...  # the workflow of conftest\n", False),
    ],
)
def test_a_helper_selects_the_tests_that_import_it_and_not_its_name_elsewhere(
    tmp_path: Path, source: str, selected: bool) -> None:
    test = tmp_path / "backend/tests/migrations/test_one.py"
    test.parent.mkdir(parents=True)
    test.write_text(source, encoding="utf-8")
    chosen = check.touched_tests(["backend/tests/migrations/workflow.py"], tmp_path)
    assert chosen == (["tests/migrations/test_one.py"] if selected else [])


def test_no_test_file_imports_a_name_that_two_directories_have() -> None:
    """pytest keeps one module of a name, so the order of the files would decide which one an import finds."""
    files = [*(ROOT / "backend/tests").rglob("*.py"), *(ROOT / "backend/src/horizon/modules").glob("**/tests/*.py")]
    by_name = [file for file in files if "conftest" in check.imports(file.read_text(encoding="utf-8"))]
    assert by_name == [], "import what tests share from a module with a name of its own"
    helpers = Counter(file.stem for file in files if file.name not in ("__init__.py", "conftest.py")
                      and not file.name.startswith("test_"))
    assert [name for name, count in helpers.items() if count > 1] == []


@pytest.mark.parametrize("name", ["backend/uv.lock", "backend/pyproject.toml", "backend/tests/migrations/conftest.py"])
def test_what_every_test_depends_on_selects_all(repo: Path, name: str) -> None:
    assert check.touched_tests([f"{SRC}/schedules.py", name], repo) is None


@pytest.mark.parametrize(
    ("changed", "areas"),
    [
        ([f"{SRC}/grants.py"], {"backend", "tools"}),
        (["docs/README.md"], {"docs", "tools"}),
        (["apps/web/src/main.tsx"], {"web", "tools"}),
        ([".github/workflows/ci.yml"], {"backend", "web", "infra", "agent", "tools"}),  # on no list: it may be anything
    ],
)
def test_the_areas_are_those_of_ci(changed: list[str], areas: set[str]) -> None:
    assert set(check.areas_of(changed)) == areas


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=root, check=True,
                   capture_output=True)


def test_committed_uncommitted_and_new_files_count_and_mains_own_do_not(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    for name in ("a", "b", "c"):
        (tmp_path / name).write_text("1", encoding="utf-8")
    git(tmp_path, "add", "."), git(tmp_path, "commit", "-qm", "base"), git(tmp_path, "switch", "-qc", "work")
    (tmp_path / "a").write_text("2", encoding="utf-8")
    git(tmp_path, "commit", "-qam", "work")
    git(tmp_path, "switch", "-q", "main")
    (tmp_path / "c").write_text("2", encoding="utf-8")
    git(tmp_path, "commit", "-qam", "someone else's"), git(tmp_path, "update-ref", "refs/remotes/origin/main", "main")
    git(tmp_path, "switch", "-q", "work")
    (tmp_path / "b").write_text("2", encoding="utf-8")
    (tmp_path / "new é").write_text("1", encoding="utf-8")

    assert check.changed_files(tmp_path) == ["a", "b", "new é"]


OWN = '"""Horizon backend."""\n\n__version__ = "{0}"\n{1}'


@pytest.mark.parametrize(("more", "left"), [("", []), ("FLAG = 1\n", ["backend/src/horizon/__init__.py"])])
def test_a_version_bump_alone_chooses_no_test(tmp_path: Path, more: str, left: list[str]) -> None:
    """With anything else in that file, it counts, and the tests that import it run."""
    version = tmp_path / "backend/src/horizon/__init__.py"
    version.parent.mkdir(parents=True)
    test = tmp_path / "backend/tests/test_api.py"
    test.parent.mkdir()
    test.write_text("from horizon import __version__\n", encoding="utf-8")
    git(tmp_path, "init", "-q", "-b", "main")
    version.write_text(OWN.format("0.6.0", ""), encoding="utf-8")
    git(tmp_path, "add", "."), git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "main")
    version.write_text(OWN.format("0.7.0", more), encoding="utf-8")

    changed = check.changed_files(tmp_path)
    assert changed == ["backend/src/horizon/__init__.py"]
    assert check.without_own_version(changed, tmp_path) == left
    assert check.touched_tests(left, tmp_path) == (["tests/test_api.py"] if left else [])


def test_the_version_is_where_the_check_looks() -> None:
    for name, pattern in check.OWN_VERSION.items():
        assert len(pattern.findall((ROOT / name).read_text(encoding="utf-8"))) == 1, name


def test_slow_tests_are_counted_by_mark_and_by_file(tmp_path: Path) -> None:
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/a.py").write_text(
        "@pytest.mark.slow\ndef test_a(): ...\n\ndef test_b(): ...\n", encoding="utf-8")
    (tmp_path / "backend/b.py").write_text(
        "pytestmark = pytest.mark.slow\ndef test_a(): ...\ndef helper(): ...\ndef test_b(): ...\n", encoding="utf-8")
    assert check.slow_tests(["a.py", "b.py"], tmp_path) == 3


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(check, "run", lambda name, cmd, cwd, guard: calls.append((name, cmd)) or "ok")
    return calls


def test_the_option_narrows_the_unit_tests_and_nothing_else(ran: list, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(check, "changed_files", lambda: [f"{SRC}/grants.py"])
    monkeypatch.setattr(check, "without_own_version", lambda changed: changed)
    monkeypatch.setattr(check, "touched_tests", lambda changed: ["tests/test_api.py"])
    assert check.main(["--changed"]) == 0
    assert {name for name, _ in ran} == {
        "ruff", "format", "mypy", "import-linter", "touched tests", check.WHOLE, check.WHOLE_STACK, "tools"}
    assert dict(ran)["touched tests"][-3:] == ["-m", "not integration and not slow", "tests/test_api.py"]
    assert "1 file(s) touched, 0 of them changed here; `ci` runs the rest" in capsys.readouterr().out


def test_a_backend_change_runs_the_tests_of_the_whole_project(ran: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "without_own_version", lambda changed: changed)
    monkeypatch.setattr(check, "touched_tests", lambda changed: [])
    monkeypatch.setattr(check, "changed_files", lambda: [f"{SRC}/unused.py"])
    assert check.main(["--changed", "backend"]) == 0
    commands = dict(ran)
    assert "whole and not integration" in commands[check.WHOLE] and "-x" not in commands[check.WHOLE]
    assert "tests/entrypoints/test_worker.py" in commands[check.WHOLE]
    assert "tests/migrations/test_run_retention.py" in commands[check.WHOLE_STACK]
    ran.clear()
    monkeypatch.setattr(check, "changed_files", lambda: ["docs/README.md"])
    assert check.main(["--changed"]) == 0
    assert not {check.WHOLE, check.WHOLE_STACK} & {name for name, _ in ran}


def test_the_tests_that_compare_with_a_list_have_the_mark() -> None:
    """Those that failed first in `ci` for want of an entry, and a whole run of either kind selects them."""
    unit, stack = check.whole_tests()
    assert {"tests/entrypoints/test_worker.py", "tests/synthetic/test_golden.py"} <= set(unit)
    assert {f"tests/migrations/test_{name}.py" for name in (
        "run_retention", "snapshot_retention", "retention_declared", "personal_data", "cross_tenant_storage",
        "tenant_isolation", "data_subjects")} <= set(stack)
    assert not set(unit) & set(stack)
    for name in unit:  # or the check without the stack would leave its marked integration tests out unsaid
        assert "mark.integration" not in (ROOT / "backend" / name).read_text(encoding="utf-8"), name
    marks = (ROOT / "backend/pyproject.toml").read_text(encoding="utf-8")
    assert '"whole: ' in marks


def test_without_the_stack_it_says_what_to_start(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(check, "answers", lambda port: port != check.STACK["minio"])
    monkeypatch.setattr(check.subprocess, "run", lambda *_, **__: pytest.fail("it ran without the stack"))
    assert check.run(check.WHOLE_STACK, ["uv"], ROOT, check.stack_is_up) == "skipped"
    said = capsys.readouterr().out
    assert "up -d --wait postgres clickhouse minio temporal" in said and "CI runs it" in said


def test_the_ports_are_those_of_the_stack() -> None:
    compose = (ROOT / "infra/docker/compose.yaml").read_text(encoding="utf-8")
    for name, port in check.STACK.items():
        block = re.search(rf"^  {name}:\n(?:    .*\n|\s*\n|  +#.*\n)+", compose, re.M)
        assert block and f"127.0.0.1:{port}:" in block[0], name


def test_a_changed_contract_is_compared_as_ci_does(ran: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "without_own_version", lambda changed: changed)
    monkeypatch.setattr(check, "touched_tests", lambda changed: [])
    monkeypatch.setattr(check, "changed_files", lambda: [f"{SRC}/unused.py"])
    assert check.main(["--changed"]) == 0
    assert check.API_BREAKING not in dict(ran)
    monkeypatch.setattr(check, "changed_files", lambda: ["api/openapi.yaml"])
    assert check.main(["--changed"]) == 0
    assert dict(ran)[check.API_BREAKING] == ["uv", "run", "--no-project", "python", "tools/api_breaking.py"]


def test_without_docker_it_says_that_ci_compares_the_contracts(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    asked: list[list[str]] = []

    def stopped(command: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        asked.append(command)
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(check.subprocess, "run", stopped)
    assert check.run(check.API_BREAKING, ["uv"], ROOT, check.docker_runs) == "skipped"
    assert [command[:2] for command in asked] == [["docker", "version"]]
    assert capsys.readouterr().out == "skip api-breaking: Docker is not running (CI runs it)\n"

    def missing(*_: object, **__: object) -> None:
        raise FileNotFoundError("docker")

    monkeypatch.setattr(check.subprocess, "run", missing)
    assert not check.docker_runs()


def test_a_changed_slow_test_file_runs_whole(ran: list, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    pins, harness = "tests/benchmarks/test_bench_pins.py", "tests/benchmarks/test_bench_harness.py"
    monkeypatch.setattr(check, "changed_files", lambda: [f"backend/{pins}"])
    monkeypatch.setattr(check, "without_own_version", lambda changed: changed)
    monkeypatch.setattr(check, "touched_tests", lambda changed: [harness, pins])
    assert check.main(["--changed", "backend"]) == 0
    assert dict(ran)["changed tests"] == [*check.UNIT, pins]
    assert dict(ran)["touched tests"] == [*check.UNIT, *check.QUICK, harness]
    left = re.search(r"and (\d+) slow test", capsys.readouterr().out)
    assert left and int(left[1]) > 10


def test_every_test_file_is_left_to_pytest_to_find(ran: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "changed_files", lambda: ["backend/uv.lock"])
    monkeypatch.setattr(check, "without_own_version", lambda changed: changed)
    assert check.main(["--changed", "backend"]) == 0
    assert dict(ran)["touched tests"] == [*check.UNIT, *check.QUICK, *check.PARALLEL]


def test_the_checks_run_together_and_say_how_long_they_took(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    together = threading.Barrier(2, timeout=10)
    monkeypatch.setattr(check, "CHECKS", {"one": [("a", [], ROOT, check.always), ("b", [], ROOT, check.always)]})
    monkeypatch.setattr(check, "run", lambda *_: "ok" if together.wait() >= 0 else "failed")
    assert check.main([]) == 0
    assert re.search(r"took: (a|b) \d+s, (a|b) \d+s\nPASSED: 2 ok", capsys.readouterr().out)


def test_without_the_option_every_check_runs(ran: list) -> None:
    assert check.main([]) == 0
    assert sorted(name for name, _ in ran) == sorted(name for checks in check.CHECKS.values() for name, *_ in checks)


def test_every_check_runs_when_the_changes_are_unknown(ran: list, monkeypatch: pytest.MonkeyPatch) -> None:
    def unknown() -> list[str]:
        raise subprocess.CalledProcessError(128, "git merge-base")

    monkeypatch.setattr(check, "changed_files", unknown)
    assert check.main(["--changed", "backend"]) == 0
    assert "pytest" in dict(ran)


def test_the_rules_ask_for_it_before_a_push() -> None:
    for name in ("AGENTS.md", ".claude/agents/verifier.md", "docs/03-engineering/development-workflow.md"):
        assert "tools/check.py --changed" in (ROOT / name).read_text(encoding="utf-8"), name
