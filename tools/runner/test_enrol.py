"""The one question `make setup` asks before a PC runs its owner's checks (issue #331)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import enrol as e


class Pc:
    """A PC whose commands succeed, except those containing `broken`."""

    def __init__(self, folder: Path, reply: str = "y", broken: str = "", platform: str = "linux") -> None:
        self.answer = folder / "config" / "ci-runner"
        self.reply, self.broken, self.platform = reply, broken, platform
        self.asked = 0
        self.installed: list[list[str]] = []

    def ask(self, question: str) -> str:
        self.asked += 1
        return self.reply

    def run(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        failed = bool(self.broken) and self.broken in command
        output = "/mnt/d/repo/infra/runner/install.sh\n" if "wslpath" in command else "ana\n"
        return subprocess.CompletedProcess(command, int(failed), output, "")

    def install(self, command: list[str]) -> int:
        self.installed.append(command)
        return int(self.broken == "install")

    def enrol(self, **options: Any) -> str:
        defaults: dict[str, Any] = {"again": False, "interactive": True, "which": lambda tool: tool}
        defaults |= {"platform": self.platform, "ask": self.ask, "run": self.run, "install": self.install}
        return e.enrol(answer=self.answer, **{**defaults, **options})


def test_asks_once(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    assert pc.enrol() == "installed"
    assert pc.asked == 1 and pc.installed[0][-1].endswith("infra/runner/install.sh")


def test_second_run_changes_nothing(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    pc.enrol()
    assert pc.enrol() == "answered"
    assert pc.asked == 1 and len(pc.installed) == 1


def test_declining_changes_nothing(tmp_path: Path) -> None:
    for reply in ("", "n"):
        pc = Pc(tmp_path / f"reply-{reply}", reply)
        assert pc.enrol() == "declined"
        assert pc.enrol() == "answered"
        assert pc.asked == 1 and pc.installed == []
        assert pc.enrol(again=True) == "declined" and pc.asked == 2


def test_missing_docker_installs_nothing(tmp_path: Path, capsys: Any) -> None:
    for tool, message in (("docker", "Docker"), ("gh", "gh auth login"), ("systemctl", "systemd")):
        pc = Pc(tmp_path, broken=tool)
        assert pc.enrol() == "missing"
        assert pc.asked == 0 and pc.installed == [] and not pc.answer.exists()
        assert message in capsys.readouterr().out


def test_missing_wsl_or_macos_installs_nothing(tmp_path: Path) -> None:
    assert Pc(tmp_path, platform="win32").enrol(which=lambda tool: None) == "missing"
    assert Pc(tmp_path, platform="darwin").enrol() == "missing"


def test_installs_inside_wsl_on_windows(tmp_path: Path) -> None:
    pc = Pc(tmp_path, platform="win32")
    assert pc.enrol() == "installed"
    assert pc.installed == [["wsl.exe", "-e", "bash", "/mnt/d/repo/infra/runner/install.sh"]]


def test_without_a_terminal_it_does_nothing(tmp_path: Path) -> None:
    pc = Pc(tmp_path)
    assert pc.enrol(interactive=False) == "skipped"
    assert pc.asked == 0 and not pc.answer.exists()


def test_a_tool_that_is_not_installed_is_reported_not_raised(tmp_path: Path) -> None:
    assert e.execute(["horizon-no-such-tool"]).returncode == 127


def test_closing_the_question_is_not_an_answer(tmp_path: Path) -> None:
    def interrupted(question: str) -> str:
        raise KeyboardInterrupt

    pc = Pc(tmp_path)
    assert pc.enrol(ask=interrupted) == "skipped"
    assert pc.installed == [] and not pc.answer.exists()


def test_a_failed_install_is_offered_again(tmp_path: Path) -> None:
    pc = Pc(tmp_path, broken="install")
    assert pc.enrol() == "failed" and not pc.answer.exists()
