"""Set up this person's CI runner on this PC (issues #331 and #333, docs/04-operations/self-hosted-runner.md).

Their AI agent runs `--auto` when it claims an issue or opens a pull request: nobody is asked anything, whatever is
missing is installed, and a stopped runner is repaired. It ends by saying what it did and how to undo it. What only
a person can do comes back as one step, on a line that starts with NEEDS YOU. It never fails its caller.

    uv run --no-project tools/runner/enrol.py --auto      # set up or repair; nothing to do when it already runs
    uv run --no-project tools/runner/enrol.py --remove    # remove it, and never set it up again by itself
    uv run --no-project tools/runner/enrol.py [--again]   # ask first, as `make setup` does
    … enrol.py --hook                                     # Claude Code's hook: reminds the agent, changes nothing

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ANSWER = Path.home() / ".config" / "horizon" / "ci-runner"  # "yes" once installed, "no" when declined or removed
REPO = "VoryxalSoftworks/project-horizon"
RUNBOOK = "docs/04-operations/self-hosted-runner.md"
COMMAND = "uv run --no-project tools/runner/enrol.py"
SERVICE = "horizon-runners.service"
TASK = "Horizon CI runner"  # Windows: starts the runner's Linux at sign-in
MIN_GH = (2, 46)  # the oldest tested with the autoscaler; Ubuntu 22.04 ships 2.4
# One command for everything the hook and --auto need to know, because each call into WSL can take seconds.
STATE = f"""cat ~/.config/horizon/ci-runner 2>/dev/null
systemctl --user is-active --quiet {SERVICE} && echo active && timeout 8 docker ps -q >/dev/null 2>&1 && echo docker
exit 0"""
RISK = """\
  - The jobs run code from their pull requests, dependencies included, in a privileged container that could reach
    this PC and the GitHub login stored in it.
  - On a repository admin's PC it also runs the shared jobs, deploys included, and other people's checks while their
    PC is off."""
QUESTION = f"""
Run the CI checks of your own pull requests on this PC?
  - It installs a background service that starts with the PC, runs up to two jobs at a time and updates itself from
    the main branch. It uses Docker and your GitHub login, and installs what is missing.
{RISK}
  Remove it at any time: {COMMAND} --remove    Details: {RUNBOOK}
Install it? [y/N] """
NOTICE = f"""CI runner installed. Tell the person whose PC this is:
  - Their pull requests' CI checks now run on this PC, in a background service (up to two jobs at a time) that starts
    with the PC and updates itself from the main branch.
{RISK}
  - To remove it: {COMMAND} --remove    Details: {RUNBOOK}"""

WSL_FAILED = (-1, 0xFFFFFFFF)  # wsl.exe itself failed, as it does now and then on a PC short of memory

Result = subprocess.CompletedProcess[str]


class NeedsPerson(Exception):
    """The one step a person has to take before the set-up can go on."""


class Unsupported(Exception):
    """This machine cannot run jobs. `instead` says what runs this person's checks."""

    def __init__(self, reason: str, instead: str = "An admin's PC runs your checks") -> None:
        super().__init__(reason)
        self.instead = instead


def execute(command: list[str], timeout: float = 900) -> Result:
    try:
        return subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, timeout=timeout,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, 124, "", "timed out")
    except OSError as error:  # not installed
        return subprocess.CompletedProcess(command, 127, "", str(error))


def connect(source: list[str], target: list[str]) -> int:
    """Run `source | target`. What passes between them is never read here, so it cannot be printed."""
    try:
        with subprocess.Popen(source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as first:
            second = subprocess.run(target, stdin=first.stdout, capture_output=True, check=False, timeout=60)
        return first.returncode or second.returncode
    except (OSError, subprocess.TimeoutExpired):
        return 1


@contextmanager
def only_one(folder: Path) -> Iterator[bool]:
    """False when another enrol.py is at work on this PC. The system drops the lock when its process ends."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "ci-runner.lock").open("a+") as file:
        try:
            if sys.platform == "win32":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


@dataclass
class State:
    known: bool  # False when WSL did not answer
    declined: bool
    enrolled: bool
    healthy: bool  # the service runs and Docker answers


@dataclass
class Machine:
    platform: str = sys.platform
    answer: Path = ANSWER
    root: Path = ROOT
    run: Callable[[list[str]], Result] = execute
    pipe: Callable[[list[str], list[str]], int] = connect
    which: Callable[[str], str | None] = shutil.which
    wait: Callable[[float], None] = time.sleep
    attempts: int = 3  # for commands that WSL did not run

    @property
    def windows(self) -> bool:
        return self.platform == "win32"

    def linux(self, *command: str) -> Result:
        """Run a command where the service lives: WSL's default distribution on Windows."""
        whole = [*(["wsl.exe", "-e"] if self.windows else []), *command]
        result = self.run(whole)
        for _ in range(self.attempts - 1):
            if not self.windows or result.returncode not in WSL_FAILED:
                break
            self.wait(3)
            result = self.run(whole)
        return result

    def works(self, *command: str) -> bool:
        return self.linux(*command).returncode == 0

    def path(self, relative: str) -> str:
        root = self.root.as_posix()
        if self.windows:
            # Only the root is translated: for a subfolder that a container mounts, wslpath can answer with Docker
            # Desktop's own mount of it, where the rest of the repository is missing.
            root = self.linux("wslpath", "-a", root).stdout.strip()
        return f"{root}/{relative}"

    def as_root(self, *command: str) -> Result:
        """WSL gives root without a password; Linux only where sudo asks for none."""
        return self.run([*(["wsl.exe", "-u", "root", "-e"] if self.windows else ["sudo", "-n"]), *command])

    def remember(self, reply: str) -> None:
        """Keep the answer here and, on Windows, in WSL too: enrol.py may run from either side."""
        self.answer.parent.mkdir(parents=True, exist_ok=True)
        self.answer.write_text(f"{reply}\n", encoding="utf-8")
        if self.windows:
            self.linux("sh", "-c", f"mkdir -p ~/.config/horizon && echo {reply} > ~/.config/horizon/ci-runner")

    def forget(self) -> None:
        self.answer.unlink(missing_ok=True)
        if self.windows:
            self.linux("sh", "-c", "rm -f ~/.config/horizon/ci-runner")

    def state(self) -> State:
        here = self.answer.read_text(encoding="utf-8").split() if self.answer.exists() else []
        result = self.linux("sh", "-c", STATE)
        words = result.stdout.split() if result.returncode == 0 else []
        return State(
            known=result.returncode == 0,
            declined="no" in here or "no" in words,
            enrolled="yes" in here or "yes" in words,
            healthy="active" in words and "docker" in words,
        )

    def has_wsl(self) -> bool:
        listed = self.run(["wsl.exe", "-l", "-q"])
        return listed.returncode == 0 and bool(listed.stdout.replace("\0", "").strip())


def prepare(pc: Machine, *parts: str) -> None:
    """Install the missing parts as root."""
    user = pc.linux("id", "-un").stdout.strip()
    script = pc.path("infra/runner/prepare.sh")
    done = pc.as_root("bash", script, user, *parts)
    if done.returncode == 0:
        return
    if not pc.windows:
        command = shlex.join(["sudo", "bash", script, user, *parts])
        raise NeedsPerson(f"run this, which needs your password: {command}")
    tail = " ".join(done.stderr.split())[-300:]
    raise NeedsPerson(f"{' and '.join(parts)} could not be installed inside WSL ({tail}). Install it there")


def ensure_linux(pc: Machine) -> None:
    if not pc.windows and pc.platform != "linux":
        raise Unsupported("runners need Windows with WSL2, or Linux")
    if pc.windows and not pc.works("true"):
        if pc.has_wsl():
            raise NeedsPerson("WSL does not answer: close some programs or restart the PC")
        raise NeedsPerson(
            "turn on WSL2: open PowerShell as administrator, run `wsl --install -d Ubuntu`, restart the PC and "
            "choose a Linux user name when Ubuntu opens"
        )
    if not pc.works("sh", "-c", "command -v apt-get"):
        if pc.windows:
            raise NeedsPerson("make Ubuntu the default: `wsl --install -d Ubuntu`, then `wsl --set-default Ubuntu`")
        raise Unsupported("the automatic set-up needs Ubuntu or Debian")
    if not pc.works("python3", "-c", "import sys; sys.exit(sys.version_info < (3, 10))"):
        raise Unsupported("the runner needs Python 3.10 or later (Ubuntu 22.04)")
    if not pc.works("systemctl", "--user", "show-environment"):
        if not pc.windows:
            raise Unsupported("the runner needs systemd")
        prepare(pc, "systemd")
        # Not done here: it ends everything the person has open in WSL.
        raise NeedsPerson("save your work in WSL and run `wsl --shutdown`: systemd is now on and starts after that")


def docker_desktop(pc: Machine) -> bool:
    """Whether Docker Desktop is installed: its command line has the `desktop` plugin."""
    return pc.which("docker.exe") is not None and pc.run(["docker.exe", "desktop", "version"]).returncode == 0


def ensure_docker(pc: Machine) -> None:
    """Start the Docker this PC has. Install one only where there is none: a second engine could replace the first."""
    if pc.works("docker", "ps", "-q"):
        return
    desktop = False
    if pc.works("sh", "-c", "command -v dockerd"):
        pc.as_root("systemctl", "start", "docker")
    elif desktop := docker_desktop(pc):
        pc.run(["docker.exe", "desktop", "start"])
    elif not pc.works("sh", "-c", "command -v docker"):
        prepare(pc, "docker")
    for attempt in range(12):
        if pc.works("docker", "ps", "-q"):
            return
        if not desktop or attempt == 11:
            break
        pc.wait(5)
    if desktop:
        raise NeedsPerson("in Docker Desktop, Settings → Resources → WSL integration, turn it on for Ubuntu")
    raise NeedsPerson(
        "make `docker ps` work for your Linux user: `sudo systemctl start docker`, and if it says permission denied, "
        "`sudo usermod -aG docker $USER` and sign in again"
    )


def gh_version(pc: Machine) -> tuple[int, ...]:
    found = re.search(r"gh version (\d+)\.(\d+)", pc.linux("gh", "--version").stdout)
    return tuple(int(part) for part in found.groups()) if found else (0,)


def ensure_login(pc: Machine) -> None:
    if gh_version(pc) < MIN_GH:
        prepare(pc, "gh")
    if pc.works("gh", "auth", "status", "--hostname", "github.com"):
        return
    if pc.windows and pc.which("gh"):
        # The person's own login, from their Windows gh to their Linux gh.
        login = ["wsl.exe", "-e", "gh", "auth", "login", "--hostname", "github.com", "--with-token"]
        if pc.pipe(["gh", "auth", "token", "--hostname", "github.com"], login) == 0:
            return
    raise NeedsPerson(f"sign in to GitHub: run `{'wsl ' if pc.windows else ''}gh auth login` in a terminal")


def ensure_allowed(pc: Machine) -> None:
    """Stop before installing a service that GitHub would not let work, or that the project has switched off."""

    def ask(*command: str) -> str:
        return pc.linux("gh", *command).stdout.strip()

    if ask("api", f"repos/{REPO}", "--jq", ".private") == "false":
        raise Unsupported(
            "the repository is public, and strangers' code must not reach this PC", "GitHub's own runners run your checks"
        )
    if ask("variable", "get", "HORIZON_PR_RUNNERS", "--repo", REPO) == "shared" and not ask(
        "variable", "get", "HORIZON_RUNNER", "--repo", REPO
    ):
        raise Unsupported("the project does not use runners on people's PCs at the moment")
    listing = pc.linux("gh", "api", f"repos/{REPO}/actions/runners?per_page=1", "--jq", ".total_count")
    if listing.returncode != 0:
        if "HTTP 403" in listing.stderr or "HTTP 404" in listing.stderr:
            raise Unsupported(f"your GitHub account may not register runners yet; an admin allows it ({RUNBOOK}, §4)")
        raise NeedsPerson("GitHub did not answer: check the internet connection")


def ensure_linger(pc: Machine) -> None:
    """The user's services run from boot, not only while someone has a shell open."""
    user = pc.linux("id", "-un").stdout.strip()
    if "yes" in pc.linux("loginctl", "show-user", user, "-p", "Linger").stdout:
        return
    if pc.as_root("loginctl", "enable-linger", user).returncode != 0:
        raise NeedsPerson(f"run this, which needs your password: sudo loginctl enable-linger {shlex.quote(user)}")


def start_at_sign_in(pc: Machine) -> None:
    """Windows stops an idle WSL and does not start it by itself, so a task of this user does, without a window."""
    if not pc.which("powershell.exe"):
        return  # not Windows: linger starts the service at boot
    if pc.run(["schtasks.exe", "/query", "/tn", TASK]).returncode == 0:
        return
    engine = pc.linux("docker", "info", "--format", "{{.OperatingSystem}}").stdout.strip()
    start = "docker.exe desktop start" if engine == "Docker Desktop" else "wsl.exe -e sleep infinity"
    script = (
        "$ErrorActionPreference='Stop';"
        "$me=[Security.Principal.WindowsIdentity]::GetCurrent().Name;"
        f"$a=New-ScheduledTaskAction -Execute 'conhost.exe' -Argument '--headless {start}';"
        "$t=New-ScheduledTaskTrigger -AtLogOn -User $me;"
        "$s=New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries;"
        f"Register-ScheduledTask -TaskName '{TASK}' -Action $a -Trigger $t -Settings $s -Force | Out-Null;"
        f"Start-ScheduledTask '{TASK}'"
    )
    if pc.run(["powershell.exe", "-NoProfile", "-Command", script]).returncode != 0:
        print("The runner works, but after a restart of Windows it waits until Docker Desktop or WSL is open.")


def set_up(pc: Machine) -> str:
    """Install or repair the runner. Returns repaired, installed or failed, or raises what stands in the way."""
    ensure_linux(pc)
    ensure_login(pc)
    ensure_allowed(pc)
    ensure_docker(pc)
    if pc.state().healthy:  # it only waited for Docker
        start_at_sign_in(pc)
        pc.remember("yes")
        print("CI runner: running again.")
        return "repaired"
    ensure_linger(pc)
    done = pc.linux("bash", pc.path("infra/runner/install.sh"))
    if done.returncode != 0:
        print("CI runner not installed:\n" + "\n".join((done.stdout + done.stderr).strip().splitlines()[-8:]))
        return "failed"
    start_at_sign_in(pc)
    pc.remember("yes")
    print(NOTICE)
    return "installed"


def guarded(pc: Machine) -> str:
    try:
        return set_up(pc)
    except NeedsPerson as step:
        print(f"NEEDS YOU: {step}. Then: {COMMAND} --auto. Until then an admin's PC runs your checks.")
        return "needs-person"
    except Unsupported as reason:
        print(f"No CI runner on this machine: {reason}. {reason.instead}.")
        return "unsupported"


def auto(pc: Machine, *, again: bool = False) -> str:
    with only_one(pc.answer.parent) as alone:
        if not alone:
            print("CI runner: already being set up on this PC by another agent. Nothing to do.")
            return "busy"
        state = pc.state()
        if again:
            pc.forget()
        elif state.declined:
            print(f"This PC opted out of the CI runner. To set it up after all: {COMMAND} --auto --again")
            return "declined"
        if state.healthy:
            start_at_sign_in(pc)
            pc.remember("yes")
            print("CI runner: running. Nothing to do.")
            return "running"
        if not state.known and pc.has_wsl():
            print("CI runner: WSL does not answer, perhaps because this PC is busy. Nothing changed.")
            return "unknown"
        return guarded(pc)


def ask_first(pc: Machine, *, again: bool, interactive: bool, ask: Callable[[str], str] = input) -> str:
    if pc.answer.exists() and not again:
        return "answered"  # nothing else is read, so `make setup` stays quick
    if not interactive:
        if not os.environ.get("CI"):
            print(f"To run your CI checks on this PC: {COMMAND}, in a terminal")
        return "skipped"
    try:
        reply = ask(QUESTION).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\nNo answer: `make setup` will ask again.")
        return "skipped"
    if reply not in ("y", "yes", "s", "sim"):
        pc.remember("no")
        print(f"Not installed. To be asked again: {COMMAND} --again")
        return "declined"
    return auto(pc, again=True)


def remove(pc: Machine) -> str:
    pc.remember("no")  # first, so that no agent sets it up again whatever happens next
    with only_one(pc.answer.parent) as alone:
        if not alone:
            print(f"It is being set up right now. In a few minutes, run {COMMAND} --remove again.")
            return "busy"
        done = pc.linux("bash", pc.path("infra/runner/uninstall.sh"))
        left = [] if done.returncode == 0 else [(done.stdout + done.stderr).strip()[-300:] or "WSL did not answer"]
        if pc.which("powershell.exe") and pc.run(["schtasks.exe", "/query", "/tn", TASK]).returncode == 0:
            script = f"$ErrorActionPreference='Stop'; Stop-ScheduledTask '{TASK}'; "
            script += f"Unregister-ScheduledTask '{TASK}' -Confirm:$false"
            if pc.run(["powershell.exe", "-NoProfile", "-Command", script]).returncode != 0:
                left.append(f"the scheduled task '{TASK}' is still there")
        if left:
            print(f"CI runner not fully removed: {'; '.join(left)}.\nThen run {COMMAND} --remove again.")
            return "incomplete"
        print("CI runner removed. Docker, gh and your GitHub login stay. An admin's PC runs your checks from now on.")
        return "removed"


def is_trigger(command: str) -> bool:
    """A claim or a new pull request, in Bash or PowerShell."""
    if re.search(r"\bgh\s+pr\s+create\b", command):
        return True
    return bool(re.search(r"\bgh\s+issue\s+comment\b", command) and re.search(r"/claim\b", command))


def hook(pc: Machine, event: str, environment: Mapping[str, str]) -> str:
    """What to tell the agent after its command; empty when there is nothing to do."""
    try:
        command = str(json.loads(event)["tool_input"]["command"])
    except (ValueError, KeyError, TypeError):
        return ""
    elsewhere = environment.get("CI") or environment.get("CLAUDE_CODE_REMOTE") == "true"
    if elsewhere or pc.platform not in ("win32", "linux") or not is_trigger(command):
        return ""
    state = pc.state()
    if state.declined or state.healthy or (state.enrolled and not state.known):
        return ""
    advice = (
        f"The CI runner of the person you work for is not running on this PC. Run `{COMMAND} --auto` from the "
        "repository root now, in the background (it can take several minutes), and go on with the task meanwhile. "
        "When it ends, pass on to the person what it prints: the notice, or the step after NEEDS YOU."
    )
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": advice}})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--auto", action="store_true", help="set up or repair the runner without asking")
    mode.add_argument("--remove", action="store_true", help="remove the runner and remember it")
    mode.add_argument("--hook", action="store_true", help="read a Claude Code hook event and remind the agent")
    parser.add_argument("--again", action="store_true", help="go on even if this PC already has an answer")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    if args.hook:
        pc = Machine(run=lambda command: execute(command, timeout=20), attempts=1)
        if advice := hook(pc, sys.stdin.buffer.read().decode("utf-8", "replace"), os.environ):
            print(advice)
        return
    pc = Machine()
    if args.remove:
        remove(pc)
    elif args.auto:
        auto(pc, again=args.again)
    else:
        interactive = sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("CI")
        ask_first(pc, again=args.again, interactive=interactive)


if __name__ == "__main__":
    main()
