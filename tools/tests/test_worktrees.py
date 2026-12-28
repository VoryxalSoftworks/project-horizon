"""`tools/worktrees.py`: what it would remove is nowhere needed, and nothing else goes (issue #558)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import worktrees  # noqa: E402


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=root, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository with the worktrees `merged` and `open`; the pull request of the first was merged."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / ".gitignore").write_text(".env\nnode_modules/\n", encoding="utf-8")
    git(root, "add", "."), git(root, "commit", "-qm", "base")
    for name in ("merged", "open"):
        git(root, "worktree", "add", "-q", "-b", name, str(tmp_path / name))
        git(tmp_path / name, "commit", "-q", "--allow-empty", "-m", name)
    pulls = {"merged": [(1, git(tmp_path / "merged", "rev-parse", "HEAD"))]}
    monkeypatch.setattr(worktrees, "merged_pulls", lambda _: pulls)
    monkeypatch.chdir(root)
    return tmp_path


def test_a_merged_one_is_listed_and_goes_only_when_asked(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cache = repo / "merged/node_modules/a.js"
    cache.parent.mkdir()
    cache.write_text("made again", encoding="utf-8")

    assert worktrees.main([]) == 0
    said = capsys.readouterr().out
    assert "(merged)" in said and "1 can go" in said and "open: no merged pull request" in said
    assert (repo / "merged").is_dir()

    assert worktrees.main(["--remove"]) == 0
    assert not (repo / "merged").exists() and (repo / "open").is_dir() and (repo / "repo").is_dir()
    assert "merged" in git(repo / "repo", "branch", "--list", "merged")  # the branch stays


def link(at: Path, to: Path) -> None:
    if sys.platform == "win32":
        import _winapi  # what pnpm makes there: a symbolic link asks for a right that people lack

        _winapi.CreateJunction(str(to), str(at))
    else:
        at.symlink_to(to, target_is_directory=True)


def test_links_go_and_what_they_lead_to_stays(repo: Path) -> None:
    kept = repo / "elsewhere/kept.txt"
    kept.parent.mkdir()
    kept.write_text("mine", encoding="utf-8")
    packages = repo / "merged/node_modules"
    packages.mkdir()
    link(packages / "pkg", kept.parent)
    (packages / "read-only.js").write_text("", encoding="utf-8")
    (packages / "read-only.js").chmod(0o444)
    link(repo / "all", kept.parent)
    worktrees.delete(repo / "all")  # the folder is a link itself
    assert not (repo / "all").exists() and kept.is_file()
    assert worktrees.main(["--remove"]) == 0
    assert not (repo / "merged").exists() and kept.read_text(encoding="utf-8") == "mine"


@pytest.mark.parametrize("name", [".gitignore", "new.txt", ".env"])
def test_one_with_something_only_here_stays(repo: Path, name: str, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "merged" / name).write_text("mine", encoding="utf-8")
    assert worktrees.main(["--remove"]) == 0
    assert (repo / "merged" / name).read_text(encoding="utf-8") == "mine"
    assert f"such as {name}" in capsys.readouterr().out


def test_one_with_a_commit_after_the_merge_stays(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    git(repo / "merged", "commit", "-q", "--allow-empty", "-m", "later")
    assert worktrees.main(["--remove"]) == 0
    assert (repo / "merged").is_dir() and "has commits that its pull request does not" in capsys.readouterr().out


def test_one_behind_its_pull_request_goes(repo: Path) -> None:
    git(repo / "merged", "reset", "-q", "--hard", "HEAD~1")  # pushed from another PC
    assert worktrees.main(["--remove"]) == 0
    assert not (repo / "merged").exists()


def test_the_one_in_use_a_locked_and_a_detached_one_stay(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    inside = repo / "merged/deep"
    inside.mkdir()
    monkeypatch.chdir(inside)
    assert worktrees.main(["--remove"]) == 0
    assert "in use here" in capsys.readouterr().out
    monkeypatch.chdir(repo / "repo")
    git(repo / "repo", "worktree", "lock", str(repo / "merged"))
    assert worktrees.main(["--remove"]) == 0
    assert "locked" in capsys.readouterr().out
    git(repo / "repo", "worktree", "unlock", str(repo / "merged"))
    git(repo / "merged", "switch", "-q", "--detach")
    assert worktrees.main(["--remove"]) == 0
    assert "on no branch" in capsys.readouterr().out and (repo / "merged").is_dir()


def test_one_that_git_cannot_read_stays_and_the_rest_is_still_looked_at(
    repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "merged/.git").unlink()  # a removal that was cut short
    assert worktrees.main(["--remove"]) == 0
    said = capsys.readouterr().out
    assert "git cannot read it" in said and "open: no merged pull request" in said and (repo / "merged").is_dir()


def test_without_gh_nothing_is_touched(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def missing(_: Path) -> dict[str, list[tuple[int, str]]]:
        raise FileNotFoundError("gh")

    monkeypatch.setattr(worktrees, "merged_pulls", missing)
    assert worktrees.main(["--remove"]) == 1
    assert "nothing was looked at" in capsys.readouterr().out and (repo / "merged").is_dir()
