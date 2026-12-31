"""Keep the work of an issue on GitHub, so that somebody else can go on with it (work-management §4).

    uv run --no-project tools/save_work.py           # sends what is committed, and says what it did
    … save_work.py --hook                            # Claude Code's hooks: after a commit, and at the end of a turn

It sends the commits of `<type>/<number>-<slug>` to the branch `wip/<number>-<slug>`. That one has no pull request and
starts no checks. No other branch is ever written. The repository is public, so the new commits are scanned for secrets
first, by gitleaks from the PATH or in Docker. Without a scanner, or with a finding, nothing is sent.

Work that is not committed stays on this PC: commit often. Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

MAIN = "refs/remotes/origin/main"
BRANCH = re.compile(r"^(?!wip/)[a-z]+/(?P<work>\d+-[a-z0-9][a-z0-9._-]*)$")
GITLEAKS = "ghcr.io/gitleaks/gitleaks:v8.28.0"  # as in ci.yml
Result = subprocess.CompletedProcess[str]


class NotSaved(Exception):
    """Why nothing was sent, for the one who works here."""


def run(command: list[str], root: Path, timeout: float = 60) -> Result:
    # Git Bash would turn the paths inside the container into Windows ones.
    environment = os.environ | {"MSYS_NO_PATHCONV": "1", "GIT_TERMINAL_PROMPT": "0"}
    try:
        return subprocess.run(command, cwd=root, env=environment, check=False, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(command, 1, "", str(error))


def git(root: Path, *args: str) -> str:
    """What git says, or nothing when it fails."""
    done = run(["git", *args], root)
    return done.stdout.strip() if done.returncode == 0 else ""


def scan(root: Path, commits: str) -> None:
    """Returns when gitleaks read these commits and found nothing."""
    if shutil.which("gitleaks"):
        command, where = ["gitleaks"], "."
    elif shutil.which("docker") and run(["docker", "image", "inspect", GITLEAKS], root, timeout=15).returncode == 0:
        common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))  # a worktree's too
        config = root / ".gitleaks.toml"
        command = ["docker", "run", "--rm", "--network", "none", "-v", f"{common}:/repo/.git:ro",
                   "-v", f"{config}:/repo/.gitleaks.toml:ro", GITLEAKS]
        where = "/repo"
    else:
        raise NotSaved(
            f"there is no secret scanner. Install gitleaks, or start Docker and run `docker pull {GITLEAKS}`")
    config_there = ".gitleaks.toml" if where == "." else f"{where}/.gitleaks.toml"
    done = run([*command, "git", where, "--no-banner", "--redact", "--config", config_there,
                f"--log-opts={commits}"], root)
    said = done.stdout + done.stderr
    scanned = re.search(r"(\d+) commits scanned", said)
    if done.returncode != 0 or scanned is None or int(scanned[1]) == 0:
        found = "gitleaks found what may be a secret. Take it out of the commits, not only of the files"
        raise NotSaved(found if "leaks found" in said and "no leaks found" not in said
                       else f"the scan for secrets did not run: {said.strip()[-300:]}")


def save(root: Path) -> str:
    """Sends what is new, and says so; nothing when there is nothing to send."""
    branch = BRANCH.match(git(root, "branch", "--show-current"))
    if branch is None or not git(root, "rev-list", "-1", f"{MAIN}..HEAD"):
        return ""
    name, head = f"wip/{branch['work']}", git(root, "rev-parse", "HEAD")
    sent_ref = f"refs/saved/{branch['work']}"  # what this clone sent last; shared by its worktrees, never pushed
    sent = git(root, "rev-parse", "--verify", "-q", sent_ref)
    if head == sent:
        return ""
    listed = run(["git", "ls-remote", "origin", f"refs/heads/{name}"], root)
    if listed.returncode != 0:
        raise NotSaved(f"GitHub does not answer: {listed.stderr.strip()[-300:]}")
    there = listed.stdout.split()[0] if listed.stdout.strip() else ""
    follows = bool(there) and run(["git", "merge-base", "--is-ancestor", there, head], root).returncode == 0
    if there and there != sent and not follows:
        raise NotSaved(f"{name} has commits of somebody else. Run `git fetch origin {name}` and look at them")
    scan(root, f"{MAIN}..{head}" + (f" ^{there}" if follows else ""))
    # After a rebase the branch moves back, so this may overwrite: only `wip/`, and only what this clone had sent.
    done = run(["git", "push", "-q", f"--force-with-lease=refs/heads/{name}:{there}", "origin",
                f"{head}:refs/heads/{name}"], root)
    if done.returncode != 0:
        raise NotSaved(f"git push failed: {done.stderr.strip()[-300:]}")
    git(root, "update-ref", sent_ref, head)
    return f"saved as {name} ({head[:8]})"


def main(argv: list[str]) -> int:
    hook = argv == ["--hook"]
    if argv and not hook:
        print(__doc__)
        return 2
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR", ".") if hook else ".")
    event: dict[str, object] = {}
    if hook:
        try:
            event = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
            root = Path(str(event.get("cwd") or root))
        except ValueError:
            pass
        if os.environ.get("CI") or not root.is_dir():
            return 0
    try:
        said = save(root)
    except NotSaved as error:
        # At the end of a turn nothing is said: the commit before has said it.
        if not hook:
            print(f"not saved: {error}", file=sys.stderr)
            return 1
        if event.get("hook_event_name") == "PostToolUse":
            told = f"The commit is only on this PC (tools/save_work.py): {error}. Go on, and tell the person."
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": told}}))
        return 0
    if said and not hook:
        print(said)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
