"""Setting up a person's CI runner on their PC (issues #331 and #333)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import enrol as e
import pytest


class Pc:
    """A PC where every command works except those in `lacks`; installing something makes it work."""

    def __init__(self, folder: Path, *lacks: str, platform: str = "win32", desktop: bool = False) -> None:
        self.lacks = {"service", *lacks}
        self.desktop, self.windows_gh = desktop, True
        self.unanswered = 0  # how many of the next commands wsl.exe fails to run
        self.ran: list[list[str]] = []
        self.pipes: list[tuple[list[str], list[str]]] = []
        self.machine = e.Machine(
            platform=platform, answer=folder / "config" / "ci-runner", root=Path("/repo"), run=self.run,
            pipe=self.pipe, which=lambda tool: tool if self.windows_gh or tool != "gh" else None, wait=lambda _: None,
        )  # fmt: skip

    def run(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        self.ran.append(command)
        text = " ".join(command)
        if self.unanswered and command[:2] == ["wsl.exe", "-e"]:
            self.unanswered -= 1
            return subprocess.CompletedProcess(command, 0xFFFFFFFF, "", "")
        if command == ["wsl.exe", "-l", "-q"]:
            listed = "" if "wsl" in self.lacks else "U\0b\0u\0n\0t\0u\0"
            return subprocess.CompletedProcess(command, int(not listed), listed, "")
        output = "ana\n" if "id -un" in text else text.split()[-1].replace("/repo", "/mnt/repo") + "\n"
        probes = {
            "wsl": "wsl.exe -e true", "apt": "command -v apt-get", "python": "version_info", "docker": "docker info",
            "systemd": "show-environment", "gh": "command -v gh", "login": "gh auth status",
            "service": "is-active", "sudo": "sudo -n", "install": "install.sh", "task": "Register-ScheduledTask",
        }  # fmt: skip
        failed = any(probe in text and part in self.lacks for part, probe in probes.items())
        if "docker.exe desktop" in text:
            failed = not self.desktop
        if not failed and "prepare.sh" in text and not text.startswith("wsl.exe -e wslpath"):
            self.lacks -= set(command)
        if not failed and "bash" in command and "install.sh" in text and "uninstall" not in text:
            self.lacks.discard("service")
        return subprocess.CompletedProcess(command, int(failed), output, "")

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
    assert pc.did("install.sh") == ["wsl.exe -e bash /mnt/repo/infra/runner/install.sh"]


def test_auto_installs_only_what_is_missing(tmp_path: Path) -> None:
    complete = Pc(tmp_path / "a")
    assert e.auto(complete.machine) == "installed"
    assert complete.did("prepare.sh") == [] and complete.pipes == []
    bare = Pc(tmp_path / "b", "docker", "gh", "login")
    assert e.auto(bare.machine) == "installed"
    script = "wsl.exe -u root -e bash /mnt/repo/infra/runner/prepare.sh ana"
    assert bare.did("prepare.sh") == [f"{script} docker", f"{script} gh"]


def test_docker_desktop_is_started_not_replaced(tmp_path: Path) -> None:
    pc = Pc(tmp_path, "docker", desktop=True)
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


def test_wsl_failing_to_answer_is_not_a_missing_runner(tmp_path: Path, capsys: Any) -> None:
    pc = Pc(tmp_path)
    e.auto(pc.machine)
    capsys.readouterr()
    pc.ran.clear()
    pc.unanswered = 2  # it answers at the third attempt
    assert e.auto(pc.machine) == "running"
    pc.unanswered = 99
    assert e.auto(pc.machine) == "unknown" and told(pc, CLAIM) == ""
    assert pc.did("install.sh") == []
    never_installed = Pc(tmp_path / "new")
    never_installed.unanswered = 99
    assert e.auto(never_installed.machine) == "needs-person"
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
    pc.ran.clear()
    assert e.auto(pc.machine) == "declined" and pc.ran == []
    assert e.auto(pc.machine, again=True) == "installed"


def test_missing_wsl_returns_one_step(tmp_path: Path, capsys: Any) -> None:
    assert e.auto(Pc(tmp_path, "wsl").machine) == "needs-person"
    out = capsys.readouterr().out
    assert out.count("NEEDS YOU") == 1 and "wsl --install" in out


@pytest.mark.parametrize(
    ("lacks", "platform", "step"),
    [
        (["systemd"], "win32", "wsl --shutdown"),
        (["docker", "sudo"], "linux", "sudo bash /repo/infra/runner/prepare.sh ana docker"),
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
    linux = Pc(tmp_path / "c", platform="linux")
    assert e.auto(linux.machine) == "installed" and linux.did("powershell") == []
    # Without the task the runner still works.
    assert e.auto(Pc(tmp_path / "d", "task").machine) == "installed"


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
    pc.lacks.add("service")
    assert told(pc, CLAIM)
    pc.machine.remember("no")
    assert told(pc, CLAIM) == ""
    assert e.hook(pc.machine, "not json", {}) == ""


def test_hook_changes_nothing(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    told(pc, CLAIM)
    assert [c[-1] for c in pc.ran] == [e.SERVICE] and not pc.machine.answer.exists()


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
    assert pc.ran == [] and pc.machine.declined()


def test_no_answer_is_not_a_no(tmp_path: Path) -> None:
    def interrupted(question: str) -> str:
        raise KeyboardInterrupt

    pc = Pc(tmp_path)
    assert e.ask_first(pc.machine, again=False, interactive=True, ask=interrupted) == "skipped"
    assert e.ask_first(pc.machine, again=False, interactive=False) == "skipped"
    assert pc.ran == [] and not pc.machine.answer.exists()
