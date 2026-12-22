"""`tools/check.py --changed`: only the checks that a branch's changes touch (issue #380)."""

from __future__ import annotations

import subprocess
import sys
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


@pytest.mark.parametrize("name", ["backend/uv.lock", "backend/pyproject.toml", "backend/tests/migrations/conftest.py"])
def test_what_every_test_depends_on_selects_all(repo: Path, name: str) -> None:
    assert check.touched_tests([f"{SRC}/schedules.py", name], repo) is None


@pytest.mark.parametrize(
    ("changed", "areas"),
    [
        ([f"{SRC}/schedules.py"], {"backend", "tools"}),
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


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(check, "run", lambda name, cmd, cwd, guard: calls.append((name, cmd)) or "ok")
    return calls


def test_the_option_narrows_the_unit_tests_and_nothing_else(ran: list, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(check, "changed_files", lambda: [f"{SRC}/schedules.py"])
    monkeypatch.setattr(check, "touched_tests", lambda changed: ["tests/test_x.py"])
    assert check.main(["--changed"]) == 0
    assert [name for name, _ in ran] == ["ruff", "format", "mypy", "import-linter", "touched tests", "tools"]
    assert dict(ran)["touched tests"][-1] == "tests/test_x.py"
    assert "1 file(s) touched; `ci` runs the rest" in capsys.readouterr().out


def test_without_the_option_every_check_runs(ran: list) -> None:
    assert check.main([]) == 0
    assert [name for name, _ in ran] == [name for checks in check.CHECKS.values() for name, *_ in checks]


def test_every_check_runs_when_the_changes_are_unknown(ran: list, monkeypatch: pytest.MonkeyPatch) -> None:
    def unknown() -> list[str]:
        raise subprocess.CalledProcessError(128, "git merge-base")

    monkeypatch.setattr(check, "changed_files", unknown)
    assert check.main(["--changed", "backend"]) == 0
    assert "pytest" in dict(ran)


def test_the_rules_ask_for_it_before_a_push() -> None:
    for name in ("AGENTS.md", ".claude/agents/verifier.md", "docs/03-engineering/development-workflow.md"):
        assert "tools/check.py --changed" in (ROOT / name).read_text(encoding="utf-8"), name
