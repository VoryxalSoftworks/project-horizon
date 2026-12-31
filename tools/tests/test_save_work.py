"""`tools/save_work.py`: only scanned commits leave this PC, only to `wip/`, and never over somebody else's (#634)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import save_work  # noqa: E402

real_run = save_work.run


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=root, check=True,
                          capture_output=True, text=True, encoding="utf-8").stdout.strip()


def commit(root: Path, text: str, *more: str) -> str:
    (root / "work.txt").write_text(text, encoding="utf-8")
    git(root, "add", "."), git(root, "commit", "-qm", text, *more)
    return git(root, "rev-parse", "HEAD")


class Scanner:
    """Stands in for gitleaks, and keeps the commits it was asked to read."""

    def __init__(self) -> None:
        self.read: list[str] = []
        self.answer = (0, "2 commits scanned.\nno leaks found")

    def __call__(self, command: list[str], root: Path, timeout: float = 60) -> save_work.Result:
        if command[0] != "gitleaks":
            return real_run(command, root, timeout)
        self.read.append(command[-1].removeprefix("--log-opts="))
        return subprocess.CompletedProcess(command, self.answer[0], "", self.answer[1])


@pytest.fixture
def scanner(monkeypatch: pytest.MonkeyPatch) -> Scanner:
    fake = Scanner()
    monkeypatch.setattr(save_work, "run", fake)
    monkeypatch.setattr(save_work.shutil, "which", lambda name: name if name == "gitleaks" else None)
    return fake


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    git(tmp_path, "clone", "-q", "origin.git", "clone")
    root = tmp_path / "clone"
    git(root, "switch", "-q", "-c", "main")
    commit(root, "base")
    git(root, "push", "-q", "origin", "main")
    git(root, "switch", "-q", "-c", "feat/7-grid")
    return root


def there(clone: Path) -> dict[str, str]:
    lines = git(clone, "ls-remote", "--heads", "origin").splitlines()
    return {ref.removeprefix("refs/heads/"): sha for sha, ref in (line.split() for line in lines)}


def test_each_new_commit_is_scanned_and_sent_to_wip_only(clone: Path, scanner: Scanner) -> None:
    assert save_work.save(clone) == ""  # nothing of its own yet
    first = commit(clone, "one")
    assert "wip/7-grid" in save_work.save(clone)
    assert there(clone) == {"main": git(clone, "rev-parse", "main"), "wip/7-grid": first}
    assert save_work.save(clone) == "" and len(scanner.read) == 1  # sent already

    second = commit(clone, "two")
    save_work.save(clone)
    assert there(clone)["wip/7-grid"] == second
    assert scanner.read == [f"{save_work.MAIN}..{first}", f"{save_work.MAIN}..{second} ^{first}"]


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ((1, "2 commits scanned.\nleaks found: 1"), "may be a secret"),
        ((1, "cannot open the config"), "did not run"),
        ((0, "0 commits scanned.\nno leaks found"), "did not run"),  # read nothing: no proof
    ],
)
def test_nothing_is_sent_without_a_clean_scan(clone: Path, scanner: Scanner, answer: tuple[int, str], why: str) -> None:
    commit(clone, "one")
    scanner.answer = answer
    with pytest.raises(save_work.NotSaved, match=why):
        save_work.save(clone)
    assert "wip/7-grid" not in there(clone)


def test_nothing_is_sent_without_a_scanner(clone: Path, scanner: Scanner, monkeypatch: pytest.MonkeyPatch) -> None:
    commit(clone, "one")
    monkeypatch.setattr(save_work.shutil, "which", lambda name: None)
    with pytest.raises(save_work.NotSaved, match="no secret scanner"):
        save_work.save(clone)
    assert "wip/7-grid" not in there(clone)


@pytest.mark.parametrize("branch", ["main", "wip/7-grid", "feat/no-number", "7-grid"])
def test_another_branch_is_left_alone(clone: Path, scanner: Scanner, branch: str) -> None:
    if branch != "main":
        git(clone, "switch", "-q", "-c", branch)
    commit(clone, "one") if branch != "main" else git(clone, "switch", "-q", "main")
    assert save_work.save(clone) == "" and set(there(clone)) == {"main"}


def test_a_rebase_is_sent_and_other_peoples_commits_are_kept(clone: Path, scanner: Scanner, tmp_path: Path) -> None:
    commit(clone, "one")
    save_work.save(clone)
    changed = commit(clone, "one, better", "--amend")
    save_work.save(clone)
    assert there(clone)["wip/7-grid"] == changed

    git(tmp_path, "clone", "-q", "origin.git", "other")
    other = tmp_path / "other"
    git(other, "switch", "-q", "-c", "feat/7-grid", "origin/wip/7-grid")  # goes on from there
    theirs = commit(other, "two")
    save_work.save(other)
    assert there(clone)["wip/7-grid"] == theirs

    commit(clone, "mine")
    git(clone, "fetch", "-q", "origin")  # knowing of them is no right to overwrite them
    with pytest.raises(save_work.NotSaved, match="somebody else"):
        save_work.save(clone)
    assert there(clone)["wip/7-grid"] == theirs


@pytest.mark.parametrize(("event", "told"), [("PostToolUse", True), ("Stop", False)])
def test_the_hook_never_fails_and_tells_the_agent_once(
    clone: Path, scanner: Scanner, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], event: str,
    told: bool,
) -> None:
    commit(clone, "one")
    scanner.answer = (1, "leaks found: 1")
    data = json.dumps({"cwd": str(clone), "hook_event_name": event}).encode()
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(save_work.sys, "stdin", type("In", (), {"buffer": type("B", (), {"read": lambda _: data})()})())
    assert save_work.main(["--hook"]) == 0
    assert ("only on this PC" in capsys.readouterr().out) == told


def test_the_scanner_is_the_one_of_ci() -> None:
    workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert save_work.GITLEAKS in workflow
