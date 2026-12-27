"""The deploy workflows ship every runtime role as one release (development-workflow §4, 13 §9).

One image per role, built once per commit and pinned by digest; one atomic `helm upgrade` of the `horizon`
chart, so the roles change together or not at all; and smoke checks of each role. Standard library and pytest
only, so the CI `workbot` job runs these without installing the backend.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
ROLES = ("api", "worker", "web")


def text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def test_every_role_is_built_once_per_commit_for_both_architectures() -> None:
    deploy = text("deploy.yml")

    for role in ROLES:
        assert f"file: infra/docker/{role}.Dockerfile" in deploy, role
        assert f"ghcr.io/voryxalsoftworks/horizon-{role}:${{{{ github.sha }}}}" in deploy, role
    assert deploy.count("platforms: linux/amd64,linux/arm64") == len(ROLES)


def test_every_environment_deploys_the_digest_of_every_role() -> None:
    deploy = text("deploy.yml")

    for job in ("sandbox", "dev", "staging", "production"):
        block = re.search(rf"^  {job}:\n((?:    .*\n|\n)+)", deploy, re.MULTILINE)
        assert block, job
        for role in ROLES:
            assert re.search(rf"{role}_digest: \$\{{\{{ needs\.\w+\.outputs\.{role}_digest \}}\}}", block.group(1)), (
                job,
                role,
            )


def test_production_promotes_the_images_built_for_the_commit() -> None:
    promote = re.search(r"^  promote:\n((?:    .*\n|\n)+)", text("deploy.yml"), re.MULTILINE)
    assert promote

    assert "for role in api worker web; do" in promote.group(1)
    assert 'image="ghcr.io/voryxalsoftworks/horizon-${role}:${{ github.sha }}"' in promote.group(1)
    for role in ROLES:
        assert f"{role}_digest: ${{{{ steps.resolve.outputs.{role}_digest }}}}" in promote.group(1), role
    assert "build-push-action" not in promote.group(1)


def test_deploy_upgrades_every_role_in_one_atomic_release() -> None:
    deploy = text("_deploy.yml")

    upgrades = re.findall(r"helm upgrade --install (\S+) (\S+)", deploy)
    assert upgrades == [("horizon", "infra/helm/horizon")]
    assert "--atomic" in deploy and "--wait" in deploy
    for name in ("horizon", *ROLES):
        assert f'infra/environments/${{{{ inputs.environment }}}}/{name}.values.yaml"' in deploy, name
    for role in ROLES:
        assert f'--set {role}.image.digest="${{{{ inputs.{role}_digest }}}}"' in deploy, role


def test_deploy_smoke_checks_every_role() -> None:
    smoke = (ROOT / "infra/scripts/smoke.sh").read_text(encoding="utf-8")

    assert "for role in api worker web scheduler; do" in smoke and 'rollout status "deploy/$release-$role"' in smoke
    assert 'forward "$release-api"' in smoke and 'forward "$release-web"' in smoke
    assert "for role in worker scheduler; do" in smoke and "app.kubernetes.io/name=horizon-$role" in smoke
    assert "bash infra/scripts/smoke.sh horizon horizon " in text("_deploy.yml")


def test_the_preview_deploys_the_same_chart() -> None:
    ci = text("ci.yml")

    assert re.search(r"helm upgrade --install horizon infra/helm/horizon\b", ci)
    assert "bash infra/scripts/smoke.sh horizon horizon preview" in ci
    built = re.search(r"for role in ([\w ]+); do\n\s+start \"\$role\" docker build -f \"infra/docker/\$role\.Dockerfile\"", ci)
    assert built and set(ROLES) <= set(built[1].split())


def test_every_role_chart_shares_the_same_conventions() -> None:
    """Helm templates are global to a release: the roles define the same helpers, byte for byte."""
    charts = ROOT / "infra/helm/horizon/charts"
    helpers = {(charts / role / "templates/_helpers.tpl").read_text(encoding="utf-8") for role in ROLES}

    assert len(helpers) == 1


def test_the_release_repeats_the_api_image_defaults_exactly() -> None:
    """The migration Job and the scheduler run the api image, and a parent chart cannot read a subchart's defaults."""

    def image_block(path: Path, indent: str) -> list[str]:
        lines = path.read_text(encoding="utf-8").splitlines()
        start = lines.index(f"{indent}image:")
        block = []
        for line in lines[start + 1 :]:
            if not line.startswith(indent + "  "):
                break
            if not line.strip().startswith("#"):
                block.append(line.strip())
        return block

    chart = ROOT / "infra/helm/horizon"
    assert image_block(chart / "values.yaml", "  ") == image_block(chart / "charts/api/values.yaml", "")
