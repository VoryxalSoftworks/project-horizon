"""The ingestion gateway ships as its own image (issue #103, ADR-0014): built by CI, non-root, running only the
gateway app."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "infra/docker/gateway.Dockerfile"


def test_the_gateway_has_its_own_image_that_runs_only_the_gateway() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    cmd = next(line for line in text.splitlines() if line.startswith("CMD "))

    assert '"horizon_gateway.app:app"' in cmd
    assert "horizon.entrypoints" not in cmd
    assert "USER 10001" in text
    assert "uv sync --locked --no-dev" in text  # the backend's one lockfile


def test_ci_builds_the_gateway_image_and_smoke_checks_it() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

    assert re.search(r"for role in [\w ]*\bgateway\b[\w ]*; do\n\s+start \"\$role\" docker build -f \"infra/docker/\$role\.Dockerfile\"", workflow)
    assert "/agent/v1/heartbeat" in workflow  # refused without a certificate
    assert "--read-only" in workflow


def test_the_wheel_ships_the_gateway_package() -> None:
    pyproject = (ROOT / "backend/pyproject.toml").read_text(encoding="utf-8")

    assert 'packages = ["src/horizon", "src/horizon_gateway"]' in pyproject
    assert 'id = "gateway-imports-core-and-ingestion"' in pyproject
