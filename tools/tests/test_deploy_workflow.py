"""The deploy workflows ship every runtime role as one release (development-workflow §4, 13 §9).

One image per role, built once per commit and pinned by digest; one atomic `helm upgrade` of the `horizon`
chart, so the roles change together or not at all; and smoke checks of each role. Standard library and pytest
only, so the CI `workbot` job runs these without installing the backend.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
STOP = ROOT / "infra/scripts/stop-workers.sh"
# On Windows `bash` may be WSL's, which sees other paths.
BASH = None if sys.platform == "win32" else shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash (the CI workbot job runs these)")
ROLES = ("api", "worker", "web")
IMAGES = (*ROLES, "console", "console-web")  # the admin console has two, its service and its app


def text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def test_every_role_is_built_once_per_commit_for_both_architectures() -> None:
    deploy = text("deploy.yml")

    for role in IMAGES:
        assert f"file: infra/docker/{role}.Dockerfile" in deploy, role
        assert f"ghcr.io/voryxalsoftworks/horizon-{role}:${{{{ github.sha }}}}" in deploy, role
    assert deploy.count("platforms: linux/amd64,linux/arm64") == len(IMAGES)


def test_every_environment_deploys_the_digest_of_every_role() -> None:
    deploy = text("deploy.yml")

    for job in ("sandbox", "dev", "staging", "production"):
        block = re.search(rf"^  {job}:\n((?:    .*\n|\n)+)", deploy, re.MULTILINE)
        assert block, job
        for role in (image.replace("-", "_") for image in IMAGES):
            assert re.search(rf"{role}_digest: \$\{{\{{ needs\.\w+\.outputs\.{role}_digest \}}\}}", block.group(1)), (
                job,
                role,
            )


def test_production_promotes_the_images_built_for_the_commit() -> None:
    promote = re.search(r"^  promote:\n((?:    .*\n|\n)+)", text("deploy.yml"), re.MULTILINE)
    assert promote

    assert f"for role in {' '.join(IMAGES)}; do" in promote.group(1)
    assert 'echo "${role//-/_}_digest=$digest"' in promote.group(1)
    assert 'image="ghcr.io/voryxalsoftworks/horizon-${role}:${{ github.sha }}"' in promote.group(1)
    for role in (image.replace("-", "_") for image in IMAGES):
        assert f"{role}_digest: ${{{{ steps.resolve.outputs.{role}_digest }}}}" in promote.group(1), role
    assert "build-push-action" not in promote.group(1)


def test_deploy_upgrades_every_role_in_one_atomic_release() -> None:
    deploy = text("_deploy.yml")

    upgrades = re.findall(r"helm upgrade --install (\S+) (\S+)", deploy)
    assert upgrades == [("horizon", "infra/helm/horizon")]
    assert "--atomic" in deploy and "--wait" in deploy
    for name in ("horizon", *ROLES, "console"):
        assert f'infra/environments/${{{{ inputs.environment }}}}/{name}.values.yaml"' in deploy, name
    for role in ROLES:
        assert f'--set {role}.image.digest="${{{{ inputs.{role}_digest }}}}"' in deploy, role
    for value, name in (("image", "console"), ("webImage", "console_web")):
        assert f'--set console.{value}.digest="${{{{ inputs.{name}_digest }}}}"' in deploy, name


def test_deploy_smoke_checks_every_role() -> None:
    smoke = (ROOT / "infra/scripts/smoke.sh").read_text(encoding="utf-8")

    assert 'for role in api "${workers[@]}" web scheduler ${provisioner:+provisioner}; do' in smoke
    assert 'rollout status "deploy/$release-$role"' in smoke
    assert 'forward "$release-api"' in smoke and 'forward "$release-web"' in smoke
    assert 'for role in "${workers[@]}" scheduler ${provisioner:+provisioner}; do' in smoke and "app.kubernetes.io/name=horizon-$role" in smoke
    assert 'forward "$release-console" 18082 deploy 8080' in smoke  # where the release has it
    assert "bash infra/scripts/smoke.sh horizon horizon " in text("_deploy.yml")


def _own_workers() -> set[str]:
    """The names of the chart's workers of their own."""
    values = (ROOT / "infra/helm/horizon/charts/worker/values.yaml").read_text(encoding="utf-8")
    block = values[values.index("\ndedicated:\n") : values.index("\ndedicatedDefaults:\n")]
    return set(re.findall(r"^  (\w+):", block, re.MULTILINE))


def test_the_smoke_checks_know_every_worker() -> None:
    own = re.search(r"^own=\(([\w ]+)\)", (ROOT / "infra/scripts/smoke.sh").read_text(encoding="utf-8"), re.MULTILINE)

    assert own and set(own.group(1).split()) == _own_workers()


def _steps(workflow: str) -> list[str]:
    return re.split(r"^      - ", workflow[workflow.index("\n    steps:\n") :], flags=re.MULTILINE)[1:]


def test_workers_that_must_not_overlap_stop_before_the_upgrade() -> None:
    deploy = text("_deploy.yml")
    steps = _steps(deploy[deploy.index("\n  deploy:\n") :])
    stop, upgrade = (
        next(i for i, step in enumerate(steps) if command in step)
        for command in ("bash infra/scripts/stop-workers.sh stop horizon horizon", "helm upgrade --install")
    )
    workers = re.search(r"^workers=\(([\w ]+)\)", STOP.read_text(encoding="utf-8"), re.MULTILINE)

    assert stop == upgrade - 1 and "if:" not in steps[stop]  # on every deploy
    assert workers and workers.group(1).split() == ["audit", "projection"]
    assert set(workers.group(1).split()) <= _own_workers()


def test_helm_takes_the_replicas_back_from_the_stop() -> None:
    """Helm 4 applies on the server, where `kubectl scale` then owns the replicas: without the flag the upgrade is
    refused. The `preview` job proves it with the same version."""
    script = (ROOT / "infra/scripts/preview-workflow.sh").read_text(encoding="utf-8")
    texts = (text("_deploy.yml"), text("ci.yml"), script)

    for upgrades in (re.findall(r"^ +helm upgrade (?:.*\\\n)*.*$", source, re.MULTILINE) for source in texts):
        assert len(upgrades) == 1 and "--force-conflicts" in upgrades[0]
    versions = re.findall(r"uses: azure/setup-helm@v4.*\n +with:\n +version: (v4\.\S+)", texts[0] + texts[1])
    assert len(versions) == 3 and len(set(versions)) == 1


def test_a_failed_deploy_starts_them_again() -> None:
    deploy = text("_deploy.yml")
    last = _steps(deploy[deploy.index("\n  deploy:\n") :])[-1]

    assert "if: failure() || cancelled()" in last
    assert "bash infra/scripts/stop-workers.sh start horizon horizon" in last


# A cluster of files: <deployment>.replicas and .annotation. `wait` fails while a file `stuck` is there.
KUBECTL = r"""#!/usr/bin/env bash
set -euo pipefail
shift 2; verb="$1"; shift
echo "$verb $*" >> calls
case "$verb" in
  get) [ -f "$2.replicas" ] || exit 0
       case "$*" in *annotations*) cat "$2.annotation" 2>/dev/null || true ;; *) cat "$2.replicas" ;; esac ;;
  annotate) printf %s "${4#*=}" > "$2.annotation" ;;
  scale) [ ! -f "$2.broken" ] || exit 1; printf %s "${3#*=}" > "$2.replicas" ;;
  wait) [ ! -f stuck ] ;;
esac
"""


@pytest.fixture
def cluster(tmp_path: Path) -> Path:
    (tmp_path / "bin").mkdir()
    kubectl = tmp_path / "bin/kubectl"
    kubectl.write_text(KUBECTL, encoding="utf-8", newline="\n")
    kubectl.chmod(0o755)
    for name, replicas in (("audit", "2"), ("projection", "3")):
        (tmp_path / f"horizon-worker-{name}.replicas").write_text(replicas, encoding="utf-8")
    return tmp_path


def _script(cluster: Path, action: str) -> int:
    assert BASH is not None
    command = f'export PATH="$PWD/bin:$PATH"; exec bash "{STOP.as_posix()}" {action} horizon horizon'
    return subprocess.run([BASH, "-c", command], cwd=cluster, check=False, capture_output=True).returncode


def _replicas(cluster: Path) -> dict[str, str]:
    return {name: (cluster / f"horizon-worker-{name}.replicas").read_text() for name in ("audit", "projection")}


@needs_bash
def test_the_stop_waits_for_the_pods_and_a_failed_deploy_gives_the_replicas_back(cluster: Path) -> None:
    assert _script(cluster, "stop") == 0
    assert _replicas(cluster) == {"audit": "0", "projection": "0"}
    calls = (cluster / "calls").read_text().splitlines()
    waited = [call for call in calls if call.startswith("wait pod --for=delete")]
    assert len(waited) == 2 and calls[-2:] == waited  # both are told first, so they end at the same time

    assert _script(cluster, "stop") == 0  # a deploy that was killed left them at 0: the next one keeps the record
    assert _script(cluster, "start") == 0
    assert _replicas(cluster) == {"audit": "2", "projection": "3"}


@needs_bash
def test_the_start_leaves_what_helm_brought_back(cluster: Path) -> None:
    assert _script(cluster, "stop") == 0
    (cluster / "horizon-worker-audit.replicas").write_text("1", encoding="utf-8")

    assert _script(cluster, "start") == 0
    assert _replicas(cluster) == {"audit": "1", "projection": "3"}


@needs_bash
def test_one_worker_that_cannot_start_does_not_keep_the_other_down(cluster: Path) -> None:
    assert _script(cluster, "stop") == 0
    (cluster / "horizon-worker-audit.broken").touch()

    assert _script(cluster, "start") != 0
    assert _replicas(cluster) == {"audit": "0", "projection": "3"}


@needs_bash
def test_a_pod_that_does_not_end_fails_the_deploy(cluster: Path) -> None:
    (cluster / "stuck").touch()

    assert _script(cluster, "stop") != 0


@needs_bash
def test_the_first_deploy_has_nothing_to_stop(cluster: Path) -> None:
    for name in ("audit", "projection"):
        (cluster / f"horizon-worker-{name}.replicas").unlink()

    assert _script(cluster, "stop") == 0
    assert _script(cluster, "start") == 0
    assert "scale" not in (cluster / "calls").read_text()


def test_the_preview_deploys_the_same_chart() -> None:
    ci = text("ci.yml")

    assert re.search(r"helm upgrade --install horizon infra/helm/horizon\b", ci)
    assert "bash infra/scripts/smoke.sh horizon horizon preview" in ci
    assert "bash infra/scripts/preview-images.sh prepare ${{ github.sha }}" in ci
    script = (ROOT / "infra/scripts/preview-images.sh").read_text(encoding="utf-8")
    loaded = re.search(r"^loaded=\(([\w -]+)\)", script, re.MULTILINE)
    assert loaded and set(IMAGES) == set(loaded[1].split())


def test_every_role_chart_shares_the_same_conventions() -> None:
    """Helm templates are global to a release: the roles define the same helpers, byte for byte."""
    charts = ROOT / "infra/helm/horizon/charts"
    helpers = {(charts / role / "templates/_helpers.tpl").read_text(encoding="utf-8") for role in (*ROLES, "console")}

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
