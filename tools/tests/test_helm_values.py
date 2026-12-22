"""The API chart renders the workload limits of every environment (13-hosting-substrates-and-sandbox §5.3).

Renders the chart with helm, so it checks what a pod receives: each deployed environment gets every
`HORIZON_LIMITS_*` variable the settings read, as a plain integer. Standard library and pytest only. Skips
where helm is not installed, unless HORIZON_REQUIRE_HELM is set (the CI infra job sets it).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "infra/helm/horizon-api"
ENVIRONMENTS = ROOT / "infra/environments"
DEPLOYED = ("sandbox", "dev", "staging", "production")

HELM = shutil.which("helm")
if HELM is None and os.environ.get("HORIZON_REQUIRE_HELM"):
    raise RuntimeError("helm is required here (HORIZON_REQUIRE_HELM is set) but not installed")
pytestmark = pytest.mark.skipif(HELM is None, reason="helm not installed (the CI infra job runs these)")


def _render(env: str, *extra: str) -> subprocess.CompletedProcess[str]:
    assert HELM is not None
    values = ENVIRONMENTS / env / "api.values.yaml"
    return subprocess.run(
        [HELM, "template", "horizon-api", str(CHART), "-f", str(values), *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def _rendered_limits(manifest: str) -> dict[str, str]:
    pairs = re.findall(r'- name: (HORIZON_LIMITS_\w+)\n\s+value: "([^"]*)"', manifest)
    return dict(pairs)


def _declared_limits(env: str) -> dict[str, int]:
    text = (ENVIRONMENTS / env / "api.values.yaml").read_text(encoding="utf-8")
    block = re.search(r"^limits:\n((?:  \w+: \d+\n)+)", text, re.MULTILINE)
    assert block, f"{env}: no limits block"
    return {name: int(value) for name, value in re.findall(r"  (\w+): (\d+)", block.group(1))}


def _settings_limit_variables() -> set[str]:
    source = (ROOT / "backend/src/horizon/core/settings.py").read_text(encoding="utf-8")
    return {f"HORIZON_{name.upper()}" for name in re.findall(r"^    (limits_\w+): int \| None", source, re.MULTILINE)}


@pytest.mark.parametrize("env", DEPLOYED)
def test_every_deployed_environment_renders_every_limit_as_an_integer(env: str) -> None:
    result = _render(env)
    assert result.returncode == 0, result.stderr

    rendered = _rendered_limits(result.stdout)

    assert set(rendered) == _settings_limit_variables()
    for name, value in _declared_limits(env).items():
        assert rendered[f"HORIZON_LIMITS_{name.upper()}"] == str(value)  # never 2e+06


@pytest.mark.parametrize("env", DEPLOYED)
def test_a_deployed_environment_without_a_limit_does_not_render(env: str) -> None:
    result = _render(env, "--set", "limits.tenants=null")

    assert result.returncode != 0
    assert "limits.tenants is required" in result.stderr


def test_preview_runs_on_local_defaults() -> None:
    result = _render("preview")
    assert result.returncode == 0, result.stderr

    assert _rendered_limits(result.stdout) == {}


def test_preview_reads_the_service_addresses_of_its_workflow_check() -> None:
    result = _render("preview")
    assert result.returncode == 0, result.stderr

    assert re.search(r"envFrom:\s*\n\s*- configMapRef:\s*\n\s*name: horizon-services", result.stdout)
