"""Setting up a person's CI runner on their PC (issues #331 and #333)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import enrol as e
import pytest


class Pc:
    """A PC where everything works except what is in `lacks`; installing or starting a thing makes it work."""

    PROBES = {
        "wsl": "wsl.exe -e true", "apt": "command -v apt-get", "python": "version_info", "docker": "docker ps -q",
        "dockerd": "command -v dockerd", "docker-cli": "command -v docker", "systemd": "show-environment",
        "login": "gh auth status", "sudo": "sudo -n", "install": "install.sh", "allowed": "actions/runners",
        "task": "schtasks.exe /query", "register": "Register-ScheduledTask",
    }  # fmt: skip

    def __init__(self, folder: Path, *lacks: str, platform: str = "win32", desktop: bool = False) -> None:
        self.lacks = {"service", "task", *lacks}
        self.desktop, self.windows_gh = desktop, True
        self.engine = "Docker Desktop" if desktop else "Ubuntu 26.04"
        self.linux_answer = ""
        self.settings = {"HORIZON_PR_RUNNERS": "", "HORIZON_RUNNER": "", ".private": "true"}
        self.unanswered = 0  # how many of the next commands wsl.exe fails to run
        self.ran: list[list[str]] = []
        self.pipes: list[tuple[list[str], list[str]]] = []
        self.machine = e.Machine(
            platform=platform, answer=folder / "config" / "ci-runner", root=Path("/my repo"), run=self.run,
            pipe=self.pipe, which=self.which, wait=lambda _: None,
        )  # fmt: skip

    def which(self, tool: str) -> str | None:
        if tool.endswith(".exe"):
            return tool if self.machine.windows else None
        return tool if self.windows_gh else None

    def run(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        self.ran.append(command)
        text = " ".join(command)
        if self.unanswered and command[:2] == ["wsl.exe", "-e"]:
            self.unanswered -= 1
            return subprocess.CompletedProcess(command, 0xFFFFFFFF, "", "")
        failed = any(probe in text and part in self.lacks for part, probe in self.PROBES.items())
        output = error = ""
        if command == ["wsl.exe", "-l", "-q"]:
            failed = "wsl" in self.lacks
            output = "" if failed else "U\0b\0u\0n\0t\0u\0"
        elif e.STATE in command:
            up = [] if "service" in self.lacks else ["active"] if "docker" in self.lacks else ["active", "docker"]
            failed, output = "wsl" in self.lacks, " ".join([self.linux_answer, *up])
        elif "id -un" in text:
            output = "ana\n"
        elif "wslpath" in command:
            failed, output = False, command[-1].replace("/my repo", "/mnt/my repo") + "\n"
        elif command[-1] == "--version":
            output = "gh version 2.4.0 (2022)" if "gh" in self.lacks else "gh version 2.46.0 (2025)"
        elif "Linger" in command:
            output = "Linger=no" if "linger" in self.lacks else "Linger=yes"
        elif "{{.OperatingSystem}}" in command:
            output = self.engine
        elif "docker.exe desktop" in text:
            failed = not self.desktop
        elif "ci-runner" in text:
            self.linux_answer = "" if "rm -f" in text else text.split("echo ")[1].split()[0]
        else:
            output = next((value for key, value in self.settings.items() if key in command), "")
            error = "gh: Forbidden (HTTP 403)" if "allowed" in self.lacks and "actions/runners" in text else ""
        if not failed:
            if any("prepare.sh" in part for part in command) and "wslpath" not in command:
                self.lacks -= set(command)
            if "systemctl start docker" in text:
                self.lacks.discard("docker")
            if "/install.sh" in command[-1] and "bash" in command:
                self.lacks.discard("service")
            if "Register-ScheduledTask" in text and "Unregister" not in text:
                self.lacks.discard("task")
        return subprocess.CompletedProcess(command, int(failed), output, error)

    def pipe(self, source: list[str], target: list[str]) -> int:
        self.pipes.append((source, target))
        self.lacks.discard("login")
        return 0

    def did(self, text: str) -> list[str]:
        return [" ".join(c) for c in self.ran if text in " ".join(c) and "wslpath" not in c]


def test_auto_asks_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("it asked"))
    pc = Pc(tmp_path)
    assert e.auto(pc.machine) == "installed"
    assert pc.did("install.sh") == ["wsl.exe -e bash /mnt/my repo/infra/runner/install.sh"]


def test_only_the_repository_root_is_translated(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    e.auto(pc.machine)
    assert {c[-1] for c in pc.ran if "wslpath" in c} == {"/my repo"}


def test_auto_installs_only_what_is_missing(tmp_path: Path) -> None:
    complete = Pc(tmp_path / "a")
    assert e.auto(complete.machine) == "installed"
    assert complete.did("prepare.sh") == [] and complete.pipes == []
    bare = Pc(tmp_path / "b", "docker", "dockerd", "docker-cli", "gh", "login")
    assert e.auto(bare.machine) == "installed"
    script = "wsl.exe -u root -e bash /mnt/my repo/infra/runner/prepare.sh ana"
    assert bare.did("prepare.sh") == [f"{script} gh", f"{script} docker"]


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_a_docker_that_exists_is_started_never_replaced(tmp_path: Path, platform: str) -> None:
    stopped = Pc(tmp_path / "a", "docker", platform=platform)
    assert e.auto(stopped.machine) == "installed" and stopped.did("systemctl start docker")
    # Another kind of Docker, or one this user may not use: the person decides.
    other = Pc(tmp_path / "b", "docker", "dockerd", platform=platform)
    assert e.auto(other.machine) == "needs-person"
    assert stopped.did("prepare.sh") == other.did("prepare.sh") == []


def test_docker_desktop_is_started_not_replaced(tmp_path: Path) -> None:
    pc = Pc(tmp_path, "docker", "dockerd", "docker-cli", desktop=True)
    assert e.auto(pc.machine) == "needs-person"  # it never answers in this fake
    assert pc.did("desktop start") and pc.did("prepare.sh") == []


def test_login_is_piped_never_shown(tmp_path: Path, capfd: Any) -> None:
    pc = Pc(tmp_path, "login")
    assert e.auto(pc.machine) == "installed"
    ((source, target),) = pc.pipes
    assert source[:3] == ["gh", "auth", "token"] and target[-1] == "--with-token"
    assert pc.did("gh auth token") == []  # `run` captures output; the login must not pass through it
    show = [e.sys.executable, "-c", "print('SECRET')"]
    swallow = [e.sys.executable, "-c", "import sys; sys.exit(sys.stdin.read().strip() != 'SECRET')"]
    assert e.connect(show, swallow) == 0
    captured = capfd.readouterr()
    assert "SECRET" not in captured.out + captured.err


def test_second_auto_changes_nothing(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    e.auto(pc.machine)
    pc.ran.clear()
    assert e.auto(pc.machine) == "running"
    assert pc.did("bash") == [] and pc.did("powershell") == []


def test_a_runner_from_before_gets_its_sign_in_task(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    pc.lacks.discard("service")
    assert e.auto(pc.machine) == "running" and len(pc.did("Register-ScheduledTask")) == 1


def test_one_set_up_at_a_time(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    with e.only_one(pc.machine.answer.parent) as alone:
        assert alone
        assert e.auto(pc.machine) == "busy" and pc.ran == []
    assert e.auto(pc.machine) == "installed"


def test_wsl_failing_to_answer_is_not_a_missing_runner(tmp_path: Path, capsys: Any) -> None:
    pc = Pc(tmp_path)
    e.auto(pc.machine)
    capsys.readouterr()
    pc.ran.clear()
    pc.unanswered = 2  # it answers at the third attempt
    assert e.auto(pc.machine) == "running"
    pc.unanswered = 99
    assert e.auto(pc.machine) == "unknown"
    pc.machine.attempts = 1
    assert told(pc, CLAIM) == ""
    assert pc.did("install.sh") == []
    never_installed = Pc(tmp_path / "new")
    never_installed.unanswered = 99
    assert e.auto(never_installed.machine) == "unknown"
    out = capsys.readouterr().out
    assert "does not answer" in out and "wsl --install" not in out


def test_a_stopped_runner_is_repaired(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    e.auto(pc.machine)
    pc.lacks.add("service")
    assert e.auto(pc.machine) == "installed"


def test_auto_ends_with_the_notice(tmp_path: Path, capsys: Any) -> None:
    e.auto(Pc(tmp_path).machine)
    out = capsys.readouterr().out
    assert "privileged container" in out and "--remove" in out and "GitHub login" in out


def test_remove_is_remembered(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    e.auto(pc.machine)
    assert e.remove(pc.machine) == "removed"
    assert pc.did("uninstall.sh") and pc.did("Unregister-ScheduledTask")
    pc.lacks.add("service")
    assert e.auto(pc.machine) == "declined"
    assert e.auto(pc.machine, again=True) == "installed"
    assert e.auto(pc.machine) == "running"


def test_a_no_from_the_other_side_of_wsl_counts(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    pc.linux_answer = "no"  # `--remove` ran inside WSL
    assert e.auto(pc.machine) == "declined" and told(pc, CLAIM) == ""
    here = Pc(tmp_path / "b")
    e.remove(here.machine)
    assert here.linux_answer == "no"  # and the other way round


def test_asking_again_survives_a_step_for_the_person(tmp_path: Path) -> None:
    pc = Pc(tmp_path, "login")
    pc.windows_gh = False
    pc.machine.remember("no")
    assert e.auto(pc.machine, again=True) == "needs-person"
    pc.lacks.discard("login")
    assert e.auto(pc.machine) == "installed"


def test_remove_says_what_is_left(tmp_path: Path, capsys: Any) -> None:
    pc = Pc(tmp_path)
    pc.PROBES = {**pc.PROBES, "uninstall": "uninstall.sh"}
    pc.lacks.add("uninstall")
    assert e.remove(pc.machine) == "incomplete" and pc.machine.state().declined
    assert "not fully removed" in capsys.readouterr().out


def test_missing_wsl_returns_one_step(tmp_path: Path, capsys: Any) -> None:
    assert e.auto(Pc(tmp_path, "wsl").machine) == "needs-person"
    out = capsys.readouterr().out
    assert out.count("NEEDS YOU") == 1 and "wsl --install" in out


@pytest.mark.parametrize(
    ("lacks", "platform", "step"),
    [
        (["systemd"], "win32", "wsl --shutdown"),
        (["docker", "dockerd", "docker-cli", "sudo"], "linux", "sudo bash '/my repo/infra/runner/prepare.sh' ana docker"),
        (["linger", "sudo"], "linux", "sudo loginctl enable-linger ana"),
        (["login"], "linux", "gh auth login"),
        (["apt"], "win32", "--set-default Ubuntu"),
    ],
)
def test_person_only_steps_are_exact(tmp_path: Path, capsys: Any, lacks: list[str], platform: str, step: str) -> None:
    pc = Pc(tmp_path, *lacks, platform=platform)
    assert e.auto(pc.machine) == "needs-person"
    assert step in capsys.readouterr().out
    assert pc.did("install.sh") == [] and not pc.machine.answer.exists()


def test_without_a_windows_login_the_person_signs_in(tmp_path: Path) -> None:
    pc = Pc(tmp_path, "login")
    pc.windows_gh = False
    assert e.auto(pc.machine) == "needs-person" and pc.pipes == []


def test_nothing_is_installed_where_github_would_refuse_it(tmp_path: Path, capsys: Any) -> None:
    not_allowed = Pc(tmp_path / "a", "docker", "dockerd", "docker-cli", "allowed")
    public, shared, fallback = Pc(tmp_path / "b"), Pc(tmp_path / "c"), Pc(tmp_path / "d")
    public.settings[".private"] = "false"
    shared.settings["HORIZON_PR_RUNNERS"] = fallback.settings["HORIZON_PR_RUNNERS"] = "shared"
    fallback.settings["HORIZON_RUNNER"] = "horizon-wsl"
    for pc in (not_allowed, public, shared):
        assert e.auto(pc.machine) == "unsupported"
        assert pc.did("prepare.sh") == pc.did("install.sh") == []
    assert "an admin allows it" in capsys.readouterr().out
    assert e.auto(fallback.machine) == "installed"  # shared jobs still need the admins' PCs


def test_auto_never_fails_the_caller(tmp_path: Path) -> None:
    assert e.auto(Pc(tmp_path / "a", "install").machine) == "failed"
    assert e.auto(Pc(tmp_path / "b", platform="darwin").machine) == "unsupported"
    assert e.auto(Pc(tmp_path / "c", "python").machine) == "unsupported"
    assert e.execute(["horizon-no-such-tool"]).returncode == 127
    assert e.connect(["horizon-no-such-tool"], ["horizon-no-such-tool"]) != 0


def test_windows_starts_wsl_at_sign_in(tmp_path: Path) -> None:
    engine = Pc(tmp_path / "a")
    e.auto(engine.machine)
    (task,) = engine.did("Register-ScheduledTask")
    assert "-AtLogOn" in task and "--headless wsl.exe -e sleep infinity" in task and "-ExecutionTimeLimit 0" in task
    desktop = Pc(tmp_path / "b", desktop=True)
    e.auto(desktop.machine)
    assert "--headless docker.exe desktop start" in desktop.did("Register-ScheduledTask")[0]
    # Docker Desktop is there, but the runner's engine is the one in Ubuntu.
    both = Pc(tmp_path / "e", desktop=True)
    both.engine = "Ubuntu 24.04.2 LTS"
    e.auto(both.machine)
    assert "--headless wsl.exe -e sleep infinity" in both.did("Register-ScheduledTask")[0]
    linux = Pc(tmp_path / "c", platform="linux")
    assert e.auto(linux.machine) == "installed" and linux.did("powershell") == []
    # Without the task the runner still works.
    assert e.auto(Pc(tmp_path / "d", "register").machine) == "installed"


# --- the hook ---------------------------------------------------------------------------------------------------


def told(pc: Pc, command: str, **environment: str) -> str:
    return e.hook(pc.machine, json.dumps({"tool_input": {"command": command}}), environment)


CLAIM = "printf '/claim' | gh issue comment 7 --body-file -"


@pytest.mark.parametrize("command", [CLAIM, "'/claim' | gh issue comment 7 -F -", 'gh  pr create --title "x"'])
def test_hook_speaks_on_claim_or_pr(tmp_path: Path, command: str) -> None:
    output = json.loads(told(Pc(tmp_path), command))["hookSpecificOutput"]
    assert output["hookEventName"] == "PostToolUse" and "--auto" in output["additionalContext"]


@pytest.mark.parametrize(
    "command", ["gh issue comment 7 --body '/update'", "gh pr view 7", "echo /claim", "gh issue comment 7 -b /claimed"]
)
def test_hook_speaks_only_on_claim_or_pr(tmp_path: Path, command: str) -> None:
    pc = Pc(tmp_path)
    assert told(pc, command) == "" and pc.ran == []


def test_hook_is_silent_when_healthy_or_declined(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    assert told(pc, CLAIM, CLAUDE_CODE_REMOTE="true") == "" and told(pc, CLAIM, CI="true") == ""
    e.auto(pc.machine)
    assert told(pc, CLAIM) == ""
    pc.lacks.add("docker")
    assert told(pc, CLAIM), "the service waits for a Docker that is stopped"
    pc.machine.remember("no")
    assert told(pc, CLAIM) == ""
    assert e.hook(pc.machine, "not json", {}) == ""


def test_hook_changes_nothing(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    told(pc, CLAIM)
    assert pc.ran == [["wsl.exe", "-e", "sh", "-c", e.STATE]] and not pc.machine.answer.exists()


# --- `make setup`, which asks -------------------------------------------------------------------------------------


def test_asks_once(tmp_path: Path) -> None:
    pc, asked = Pc(tmp_path), []
    ask = lambda question: asked.append(question) or "y"  # noqa: E731
    assert e.ask_first(pc.machine, again=False, interactive=True, ask=ask) == "installed"
    assert e.ask_first(pc.machine, again=False, interactive=True, ask=ask) == "answered"
    assert len(asked) == 1


def test_declining_changes_nothing(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    assert e.ask_first(pc.machine, again=False, interactive=True, ask=lambda _: "") == "declined"
    assert pc.did("install.sh") == [] and pc.machine.state().declined


def test_no_answer_is_not_a_no(tmp_path: Path) -> None:
    def interrupted(question: str) -> str:
        raise KeyboardInterrupt

    pc = Pc(tmp_path)
    assert e.ask_first(pc.machine, again=False, interactive=True, ask=interrupted) == "skipped"
    assert e.ask_first(pc.machine, again=False, interactive=False) == "skipped"
    assert pc.ran == [] and not pc.machine.answer.exists()


def test_hook_reads_any_title(tmp_path: Path) -> None:
    """The event is UTF-8 whatever the PC's own encoding; the hook must not fail on it."""
    event = json.dumps({"tool_input": {"command": 'gh pr view --title "Á Í ”"'}}, ensure_ascii=False).encode()
    script = [e.sys.executable, str(Path(e.__file__)), "--hook"]
    done = subprocess.run(script, input=event, capture_output=True, check=False, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
