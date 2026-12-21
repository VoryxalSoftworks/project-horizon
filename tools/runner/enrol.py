"""Offer to run this person's CI checks on this PC (issue #331, docs/04-operations/self-hosted-runner.md).

`make setup` calls it. It asks once and remembers the answer; after a yes it runs infra/runner/install.sh, inside
WSL2 on Windows. It never makes `make setup` fail: without WSL2, Docker or a `gh` login it says what is missing and
installs nothing, and without a terminal (CI, an agent) it does nothing.

    uv run --no-project tools/runner/enrol.py [--again]     # --again: ask even if already answered
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ANSWER = Path.home() / ".config" / "horizon" / "ci-runner"  # "yes" once installed, "no" when declined
RUNBOOK = "docs/04-operations/self-hosted-runner.md"
QUESTION = f"""
Run the CI checks of your own pull requests on this PC?
  - It installs a background service that starts with the PC, runs up to two jobs at a time and updates itself
    from the main branch.
  - It uses your GitHub login (gh) and Docker. The jobs run code from your pull requests, dependencies included,
    in a privileged container that could reach this PC.
  - If you are a repository admin, it also runs the shared jobs, deploys included, and other people's checks
    while their PC is off.
  Details, and how to remove it: {RUNBOOK}
Install it? [y/N] """

Run = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def execute(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    except OSError as error:  # not installed
        return subprocess.CompletedProcess(command, 127, "", str(error))


def inside(platform: str) -> list[str]:
    """What puts a command in the Linux that runs the service: WSL's default distribution on Windows."""
    return ["wsl.exe", "-e"] if platform == "win32" else []


def missing(platform: str, run: Run, which: Callable[[str], str | None]) -> str | None:
    """What this PC lacks to run checks, with what to do about it; None when it is ready."""
    if platform not in ("win32", "linux"):
        return "runners need Linux, or Windows with WSL2. An admin's PC runs your checks instead"
    if platform == "win32" and (which("wsl.exe") is None or run(["wsl.exe", "-e", "true"]).returncode != 0):
        return "WSL2 is missing: run `wsl --install -d Ubuntu`"
    prefix = inside(platform)
    if run([*prefix, "systemctl", "--user", "show-environment"]).returncode != 0:
        return "systemd is off: set `systemd=true` under `[boot]` in /etc/wsl.conf"
    if run([*prefix, "python3", "-c", "import sys; sys.exit(sys.version_info < (3, 10))"]).returncode != 0:
        return "Python 3.10 or later is missing: use Ubuntu 22.04 or later"
    if run([*prefix, "docker", "info"]).returncode != 0:
        return "Docker does not answer: start it (on Windows, with WSL integration on for your distribution)"
    if run([*prefix, "gh", "auth", "status"]).returncode != 0:
        where = "in Ubuntu, " if platform == "win32" else ""
        return f"GitHub CLI is not logged in: {where}install `gh` and run `gh auth login`"
    return None


def install_command(platform: str, root: Path, run: Run) -> list[str]:
    script = (root / "infra" / "runner" / "install.sh").as_posix()
    if platform == "win32":
        script = run(["wsl.exe", "-e", "wslpath", "-a", script]).stdout.strip()
    return [*inside(platform), "bash", script]


def enrol(
    *,
    platform: str,
    answer: Path,
    again: bool,
    interactive: bool,
    ask: Callable[[str], str],
    run: Run,
    install: Callable[[list[str]], int],
    which: Callable[[str], str | None] = shutil.which,
    root: Path = ROOT,
) -> str:
    """Returns what happened: skipped, answered, missing, declined, failed or installed."""
    if answer.exists() and not again:
        return "answered"
    if not interactive:
        if not os.environ.get("CI"):
            print("To run your CI checks on this PC, in a terminal: uv run --no-project tools/runner/enrol.py")
        return "skipped"
    lacks = missing(platform, run, which)
    if lacks:
        print(f"CI runner not offered: {lacks}. Then run `make setup` again. Details: {RUNBOOK}")
        return "missing"
    try:
        reply = ask(QUESTION).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\nNo answer: `make setup` will ask again.")
        return "skipped"
    if reply not in ("y", "yes", "s", "sim"):
        answer.parent.mkdir(parents=True, exist_ok=True)
        answer.write_text("no\n", encoding="utf-8")
        print("Not installed. To be asked again: uv run --no-project tools/runner/enrol.py --again")
        return "declined"
    if platform == "win32":
        # Let the service run without an open shell; as root here, so install.sh needs no sudo password.
        user = run(["wsl.exe", "-e", "id", "-un"]).stdout.strip()
        run(["wsl.exe", "-u", "root", "-e", "loginctl", "enable-linger", user])
    if install(install_command(platform, root, run)) != 0:
        print(f"The CI runner was not installed; the output above says why. Details: {RUNBOOK}")
        return "failed"
    answer.parent.mkdir(parents=True, exist_ok=True)
    answer.write_text("yes\n", encoding="utf-8")
    return "installed"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--again", action="store_true", help="ask even if this PC already has an answer")
    args = parser.parse_args()
    enrol(
        platform=sys.platform,
        answer=ANSWER,
        again=args.again,
        interactive=sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("CI"),
        ask=input,
        run=execute,
        install=lambda command: subprocess.run(command, check=False).returncode,
    )


if __name__ == "__main__":
    main()
