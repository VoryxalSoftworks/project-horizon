"""The ingestion gateway ships as its own image (issue #103, ADR-0014): built by CI, non-root, running only the
gateway app."""

import re
import tomllib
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
    script = (ROOT / "infra/scripts/preview-images.sh").read_text(encoding="utf-8")

    assert re.search(r"^images=\([\w -]*\bgateway\b[\w -]*\)", script, re.MULTILINE)
    check = script[script.index("    check-gateway)") : script.index("    check-worker)")]
    assert "/agent/v1/heartbeat" in check and '"$code" = 401' in check  # refused without a certificate
    assert "--read-only" in check


def test_the_wheel_ships_the_gateway_package() -> None:
    pyproject = tomllib.loads((ROOT / "backend/pyproject.toml").read_text(encoding="utf-8"))

    assert "src/horizon_gateway" in pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
    assert "gateway-imports-core-and-ingestion" in {one["id"] for one in pyproject["tool"]["importlinter"]["contracts"]}


def test_no_other_image_ships_or_starts_the_admin_console() -> None:
    """The images copy all of `backend/src`, so the console stays out of the build context (ADR-0031)."""
    context = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    # The last matching line decides.
    assert context.index("backend/src/horizon_console") > context.index("!backend/src/**")
    assert not [line for line in context if line.startswith("!") and "horizon_console" in line]
    # Its own two have ignore files of their own (test_console_deployment.py).
    for dockerfile in (ROOT / "infra/docker").glob("*.Dockerfile"):
        if not dockerfile.name.startswith("console"):
            assert "horizon_console" not in dockerfile.read_text(encoding="utf-8"), dockerfile.name
            assert not dockerfile.with_name(f"{dockerfile.name}.dockerignore").exists(), dockerfile.name


def test_no_image_ships_the_supplier_portal() -> None:
    """It is for people from outside (ADR-0036): it gets an image of its own, or none."""
    context = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    assert context.index("backend/src/horizon_portal") > context.index("!backend/src/**")
    for each in (ROOT / "infra/docker").glob("*.Dockerfile*"):
        text = each.read_text(encoding="utf-8")
        assert "horizon_portal" not in text and "apps/portal" not in text, each.name
