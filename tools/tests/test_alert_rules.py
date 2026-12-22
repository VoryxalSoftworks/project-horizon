"""The alert rule files (12-observability §3): each alert says how severe it is and where its runbook is, and has a
`promtool` test. The `infra` job of ci runs those tests. Standard library only, so the rules are read as text."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ALERTS = ROOT / "infra" / "observability" / "alerts"
RULES = sorted(path for path in ALERTS.glob("*.yaml") if not path.name.endswith(".test.yaml"))


def alerts(path: Path) -> dict[str, str]:
    parts = re.split(r"^ *- alert: (\w+)$", path.read_text(encoding="utf-8"), flags=re.MULTILINE)[1:]
    return dict(zip(parts[::2], parts[1::2], strict=True))


def anchors(path: Path) -> set[str]:
    headings = re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


def test_there_are_rules() -> None:
    assert RULES


@pytest.mark.parametrize("path", RULES, ids=lambda path: path.name)
def test_every_alert_has_a_severity_a_runbook_and_a_test(path: Path) -> None:
    tests = path.with_name(f"{path.stem}.test.yaml").read_text(encoding="utf-8")
    assert alerts(path)
    for name, body in alerts(path).items():
        assert re.search(r"severity: sev[1-4]", body), name
        runbook = re.search(r"runbook: (\S+)#(\S+)", body)
        assert runbook, name
        assert runbook.group(2) in anchors(ROOT / runbook.group(1)), name
        assert re.search(rf"alertname: {name}\n\s+exp_alerts:\n", tests), f"{name}: no test expects it to fire"


def test_ci_runs_the_rules_own_tests() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "infra/observability/alerts" in ci and "promtool" in ci
