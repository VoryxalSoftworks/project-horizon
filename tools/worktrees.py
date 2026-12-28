"""List the worktrees whose pull request was merged, and remove them when asked (issue #558).

    uv run --no-project tools/worktrees.py            # says which could go, and why each other one stays
    uv run --no-project tools/worktrees.py --remove   # removes those

A worktree goes only if its branch is that of a merged pull request that has all of its commits, and if nothing in it is
only here: no change, no new file, and no ignored file besides caches and installed packages. The main worktree, the one
this runs in, a locked one and one without a branch stay. The branches stay too. `git worktree remove` is never forced.
Caches and installed packages go first: on Windows git takes minutes for them, and leaves the links of pnpm behind.

Needs `gh`, signed in.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

AT_ONCE = 4  # worktrees looked at
# Made again by a command: caches, installed packages and build output.
MADE_AGAIN = re.compile(
    r"(^|/)(__pycache__|node_modules|\.venv|\.[a-z_]+_cache|dist|storybook-static|test-results|\.coverage"
    r"|bridge-agent/bin)/?$"
)
MERGED = ["gh", "pr", "list", "--state", "merged", "--limit", "1000", "--json", "number,headRefName,headRefOid"]


@dataclass(frozen=True, slots=True)
class Worktree:
    path: str
    head: str
    branch: str | None  # None: detached
    locked: bool


def git(where: str | Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(where), *args], check=False, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def output(where: str | Path, *args: str) -> str:
    done = git(where, *args)
    if done.returncode:
        raise RuntimeError(f"git {' '.join(args)} in {where}: {done.stderr.strip()}")
    return done.stdout


def worktrees(root: Path) -> list[Worktree]:
    """All of them, the main one first."""
    found = []
    for block in output(root, "worktree", "list", "--porcelain").strip().split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        branch = fields.get("branch")
        found.append(Worktree(fields["worktree"], fields.get("HEAD", ""),
                              branch.removeprefix("refs/heads/") if branch else None, "locked" in fields))
    return found


def merged_pulls(root: Path) -> dict[str, list[tuple[int, str]]]:
    """The merged pull requests of each branch: number and last commit."""
    done = subprocess.run(MERGED, check=True, cwd=root, capture_output=True, text=True, encoding="utf-8")
    pulls: dict[str, list[tuple[int, str]]] = {}
    for pull in json.loads(done.stdout):
        pulls.setdefault(pull["headRefName"], []).append((pull["number"], pull["headRefOid"]))
    return pulls


def has_all_commits(root: Path, head: str, number: int, last: str) -> bool:
    if head == last:
        return True
    if git(root, "cat-file", "-e", last).returncode:  # pushed from elsewhere
        git(root, "fetch", "-q", "origin", f"refs/pull/{number}/head")
    return git(root, "merge-base", "--is-ancestor", head, last).returncode == 0


def why_it_stays(one: Worktree, pulls: dict[str, list[tuple[int, str]]], root: Path, here: Path) -> str | None:
    """None when it may go."""
    if here.is_relative_to(Path(one.path).resolve()):
        return "in use here"
    if one.locked:
        return "locked"
    if one.branch is None:
        return "on no branch"
    if not Path(one.path).is_dir():
        return "its folder is gone: `git worktree prune`"
    of_branch = pulls.get(one.branch)
    if not of_branch:
        return "no merged pull request"
    if not any(has_all_commits(root, one.head, *pull) for pull in of_branch):
        return "has commits that its pull request does not"
    status = git(one.path, "status", "--porcelain", "--ignored", "-z")
    if status.returncode or not (Path(one.path) / ".git").exists():
        return "git cannot read it: perhaps it is being removed, or that was cut short"
    lines = [line for line in status.stdout.split("\0") if line]
    only_here = [line[3:] for line in lines if not (line.startswith("!! ") and MADE_AGAIN.search(line[3:]))]
    if only_here:
        return f"has {len(only_here)} change(s) or local file(s), such as {only_here[0]}"
    return None


def delete(path: Path) -> None:
    """A folder with all in it. A link goes, and what it leads to stays."""

    def writable(again: Callable[[str], object], name: str, _: object) -> None:
        os.chmod(name, stat.S_IWRITE)
        again(name)

    if path.is_symlink():
        path.unlink()
    elif path.is_junction():
        path.rmdir()
    elif path.is_dir():
        whole = os.path.abspath(path)  # not `resolve`, which follows links
        shutil.rmtree(f"\\\\?\\{whole}" if os.name == "nt" else whole, onexc=writable)


def remove(one: Worktree, root: Path) -> str | None:
    """Why it could not go, if so."""
    try:
        ignored = output(one.path, "status", "--porcelain", "--ignored", "-z").split("\0")
        for name in (line[3:] for line in ignored if line.startswith("!! ") and MADE_AGAIN.search(line[3:])):
            delete(Path(one.path, name))
    except (OSError, RuntimeError) as error:
        return str(error)
    done = git(root, "-c", "core.longpaths=true", "worktree", "remove", one.path)
    return done.stderr.strip() or "git refused" if done.returncode else None


def main(argv: list[str]) -> int:
    if set(argv) - {"--remove"}:
        print(__doc__)
        return 2
    here = Path.cwd().resolve()
    try:
        first, *others = worktrees(here)
        pulls = merged_pulls(here)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"nothing was looked at: {getattr(error, 'stderr', None) or error}")
        return 1
    root = Path(first.path)
    failed, may_go = 0, []
    with ThreadPoolExecutor(AT_ONCE) as pool:  # each reads a whole folder
        for one, reason in zip(others, pool.map(lambda one: why_it_stays(one, pulls, root, here), others), strict=True):
            if reason is None:
                may_go.append(one)
            else:
                print(f"stays  {one.path}: {reason}", flush=True)
    for one in may_go:
        if "--remove" not in argv:
            print(f"merged {one.path} ({one.branch})")
            continue
        problem = remove(one, root)
        failed += problem is not None
        print(f"FAILED {one.path}: {problem}" if problem else f"removed {one.path}", flush=True)
    if may_go and "--remove" not in argv:
        print(f"{len(may_go)} can go: run this again with --remove, once nobody works in them")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
