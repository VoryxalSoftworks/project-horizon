"""The `horizon` chart renders every runtime role and the migration job for every environment.

Renders the chart with helm, so it checks what a pod receives: each deployed environment gets every
`HORIZON_LIMITS_*` variable the settings read, as a plain integer (13-hosting-substrates-and-sandbox §5.3),
images pinned by digest, the sandbox requests within its capacity budget (§5.1), and migrations that run before
any pod changes, as the only role that holds the migration credentials (08-multi-tenancy-and-security §4.3).
Standard library and pytest only. Skips where helm is not installed, unless HORIZON_REQUIRE_HELM is set (the CI
infra job sets it).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "infra/helm/horizon"
ENVIRONMENTS = ROOT / "infra/environments"
DEPLOYED = ("sandbox", "dev", "staging", "production")
ROLES = ("api", "worker", "web")
DIGESTS = [f"--set={role}.image.digest=sha256:{str(i) * 64}" for i, role in enumerate(ROLES, start=1)]

HELM = shutil.which("helm")
if HELM is None and os.environ.get("HORIZON_REQUIRE_HELM"):
    raise RuntimeError("helm is required here (HORIZON_REQUIRE_HELM is set) but not installed")
pytestmark = pytest.mark.skipif(HELM is None, reason="helm not installed (the CI infra job runs these)")


def values_files(env: str) -> list[str]:
    """The files `_deploy.yml` passes, in its order: the release's, then one per role."""
    return [str(ENVIRONMENTS / env / f"{name}.values.yaml") for name in ("horizon", *ROLES)]


def _render(env: str, *extra: str) -> subprocess.CompletedProcess[str]:
    assert HELM is not None
    pinned = DIGESTS if env in DEPLOYED else []
    files = [arg for path in values_files(env) for arg in ("-f", path)]
    return subprocess.run(
        [HELM, "template", "horizon", str(CHART), *files, *pinned, *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def rendered(env: str, *extra: str) -> dict[tuple[str, str], str]:
    """(kind, name) → the manifest's text."""
    result = _render(env, *extra)
    assert result.returncode == 0, result.stderr
    documents = {}
    for document in re.split(r"^---\s*$", result.stdout, flags=re.MULTILINE):
        kind = re.search(r"^kind: (\w+)$", document, re.MULTILINE)
        name = re.search(r"^metadata:\n(?:  .*\n)*?  name: (\S+)$", document, re.MULTILINE)
        if kind and name:
            documents[(kind.group(1), name.group(1))] = document
    return documents


def _rendered_limits(manifest: str) -> dict[str, str]:
    return dict(re.findall(r'- name: (HORIZON_LIMITS_\w+)\n\s+value: "([^"]*)"', manifest))


def _declared_limits(env: str) -> dict[str, int]:
    text = (ENVIRONMENTS / env / "api.values.yaml").read_text(encoding="utf-8")
    block = re.search(r"^  limits:\n((?:    \w+: \d+\n)+)", text, re.MULTILINE)
    assert block, f"{env}: no limits block"
    return {name: int(value) for name, value in re.findall(r"    (\w+): (\d+)", block.group(1))}


def _settings_limit_variables() -> set[str]:
    source = (ROOT / "backend/src/horizon/core/settings.py").read_text(encoding="utf-8")
    return {f"HORIZON_{name.upper()}" for name in re.findall(r"^    (limits_\w+): int \| None", source, re.MULTILINE)}


def _cpu(value: str) -> float:
    return float(value[:-1]) / 1000 if value.endswith("m") else float(value)


def _gib(value: str) -> float:
    units = {"Mi": 1 / 1024, "Gi": 1.0}
    return float(value[:-2]) * units[value[-2:]]


def _requests(manifest: str) -> tuple[float, float]:
    pairs = re.findall(r"requests:\n\s+cpu: (\S+)\n\s+memory: (\S+)", manifest)
    return sum(_cpu(c) for c, _ in pairs), sum(_gib(m) for _, m in pairs)


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_every_environment_renders_every_role(env: str) -> None:
    manifests = rendered(env)

    for role in (*ROLES, "scheduler"):
        assert ("Deployment", f"horizon-{role}") in manifests, role
    assert ("Service", "horizon-api") in manifests
    assert ("Service", "horizon-web") in manifests
    assert ("Job", "horizon-migrations") in manifests


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_the_web_app_learns_its_identity_provider_from_the_values(env: str) -> None:
    issuer = "https://id.example.com/realms/horizon"
    manifests = rendered(env, f"--set=web.signIn.issuer={issuer}")
    unset = rendered(env, "--set=web.signIn.issuer=")

    assert _web_config(manifests) == {"issuer": issuer}
    assert _web_config(unset) == {"issuer": ""}  # the app says that sign-in isn't configured
    deployment = manifests[("Deployment", "horizon-web")]
    assert "mountPath: /usr/share/nginx/html/config.json" in deployment
    checksum = re.compile(r"checksum/config: (\w+)")
    assert checksum.findall(deployment) != checksum.findall(unset[("Deployment", "horizon-web")])  # pods restart


def mounted_files(manifests: dict[tuple[str, str], str]) -> dict[str, str]:
    """What the `web` pod mounts from its ConfigMap: path in the container → text."""
    config, deployment = manifests[("ConfigMap", "horizon-web")], manifests[("Deployment", "horizon-web")]
    blocks = re.findall(r"^  (\S+): \|\n((?:    .*\n?|\n)+)", config, re.MULTILINE)
    data = {name: re.sub(r"^    ", "", text, flags=re.MULTILINE) for name, text in blocks}
    mounts = re.findall(r"mountPath: ([^\s,]+), subPath: ([^\s,]+)", deployment)
    return {path: data[name] for path, name in mounts}


def _web_config(manifests: dict[tuple[str, str], str]) -> dict[str, str]:
    return dict(json.loads(mounted_files(manifests)["/usr/share/nginx/html/config.json"]))


def _policy_origins(manifests: dict[tuple[str, str], str]) -> dict[str, str]:
    text = mounted_files(manifests)["/etc/nginx/conf.d/csp-origins.inc"]
    return dict(re.findall(r'^set \$(\w+) "([^"]*)";$', text, re.MULTILINE))


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_the_web_apps_security_policy_learns_its_origins_from_the_values(env: str) -> None:
    provider, store = "https://id.example.com:8443", "https://lake.example.com"
    values = (f"--set=web.signIn.issuer={provider}/realms/horizon", f"--set=web.objectStore.origin={store}")
    manifests = rendered(env, *values)

    assert _policy_origins(manifests) == {"csp_identity_provider": provider, "csp_object_store": store}
    unset = rendered(env, "--set=web.signIn.issuer=", "--set=web.objectStore.origin=")
    assert _policy_origins(unset) == {"csp_identity_provider": "", "csp_object_store": ""}


@pytest.mark.parametrize("name", ("signIn.issuer", "objectStore.origin"))
@pytest.mark.parametrize(
    "value",
    (
        "*",
        "https:",
        "https://*.example.com",
        "id.example.com",
        "https://a.example.com; script-src *",
        'https://a.example.com"',
        "https://$host",
    ),
)
def test_a_value_that_would_widen_the_security_policy_does_not_render(name: str, value: str) -> None:
    result = _render("dev", f"--set-string=web.{name}={value}")

    assert result.returncode != 0
    assert f"web.{name}" in result.stderr


def test_an_object_store_with_a_path_does_not_render() -> None:
    # A path in a policy's source allows only that exact file.
    result = _render("dev", "--set=web.objectStore.origin=https://lake.example.com/bucket")

    assert result.returncode != 0
    assert "web.objectStore.origin" in result.stderr


@pytest.mark.parametrize("env", DEPLOYED)
def test_deployed_images_are_pinned_by_digest(env: str) -> None:
    images = re.findall(r"^\s+image: (\S+)$", "\n".join(rendered(env).values()), re.MULTILINE)

    assert images and all("@sha256:" in image for image in images), images


@pytest.mark.parametrize("env", DEPLOYED)
def test_a_deployed_environment_without_a_digest_does_not_render(env: str) -> None:
    result = _render(env, "--set=worker.image.digest=")

    assert result.returncode != 0
    assert "image.digest is required" in result.stderr


@pytest.mark.parametrize("env", DEPLOYED)
def test_every_deployed_environment_renders_every_limit_as_an_integer(env: str) -> None:
    limits = _rendered_limits(rendered(env)[("Deployment", "horizon-api")])

    assert set(limits) == _settings_limit_variables()
    for name, value in _declared_limits(env).items():
        assert limits[f"HORIZON_LIMITS_{name.upper()}"] == str(value)  # never 2e+06


@pytest.mark.parametrize("env", DEPLOYED)
def test_a_deployed_environment_without_a_limit_does_not_render(env: str) -> None:
    result = _render(env, "--set=api.limits.tenants=null")

    assert result.returncode != 0
    assert "limits.tenants is required" in result.stderr


def test_sandbox_requests_fit_the_capacity_budget() -> None:
    doc = (ROOT / "docs/01-architecture/13-hosting-substrates-and-sandbox.md").read_text(encoding="utf-8")
    row = re.search(r"^\| Horizon `api`.*?\| 1 each \| ([\d.]+) \| ([\d.]+) GiB \|", doc, re.MULTILINE)
    assert row, "the Horizon row of the capacity budget (§5.1)"
    cpu_budget, memory_budget = float(row.group(1)), float(row.group(2))
    manifests = rendered("sandbox")

    pods = [text for (kind, _), text in manifests.items() if kind == "Deployment"]
    cpu, memory = (sum(values) for values in zip(*(_requests(text) for text in pods), strict=True))

    assert cpu <= cpu_budget, cpu
    assert memory <= memory_budget, memory


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_the_worker_runs_one_container_per_task_queue(env: str) -> None:
    worker = rendered(env)[("Deployment", "horizon-worker")]

    queues = re.findall(r'- "--task-queue"\n\s+- "([\w-]+)"', worker)
    assert queues and len(queues) == len(set(queues)), queues


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_worker_pods_outlive_the_shutdown_window(env: str) -> None:
    worker = rendered(env)[("Deployment", "horizon-worker")]

    grace = re.search(r"terminationGracePeriodSeconds: (\d+)", worker)
    shutdown = re.search(r'- name: HORIZON_WORKER_SHUTDOWN_SECONDS\n\s+value: "(\d+)"', worker)
    assert grace and shutdown
    assert int(grace.group(1)) > int(shutdown.group(1))


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_the_scheduler_runs_the_apis_image_with_its_own_secret(env: str) -> None:
    manifests = rendered(env)
    scheduler = manifests[("Deployment", "horizon-scheduler")]

    assert 'command: ["python", "-m", "horizon.entrypoints.scheduler"]' in scheduler
    image = re.compile(r"^\s+image: (\S+)$", re.MULTILINE)
    assert image.findall(scheduler) == image.findall(manifests[("Deployment", "horizon-api")])
    sources = re.findall(r"(secretRef|configMapRef):\n\s+name: (\S+)", scheduler)
    assert sources == [("secretRef", "horizon-scheduler") if env in DEPLOYED else ("configMapRef", "horizon-services")]


@pytest.mark.parametrize("env", DEPLOYED)
def test_a_deployed_scheduler_without_its_secret_does_not_render(env: str) -> None:
    result = _render(env, "--set-json=scheduler.envFrom=[]")

    assert result.returncode != 0
    assert "scheduler.envFrom must name the scheduler's Secret" in result.stderr


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_the_scheduler_runs_two_replicas(env: str) -> None:
    assert re.search(r"^  replicas: 2$", rendered(env)[("Deployment", "horizon-scheduler")], re.MULTILINE)


def _scheduler_source(path: str, pattern: str) -> str:
    found = re.search(pattern, (ROOT / "backend/src/horizon" / path).read_text(encoding="utf-8"), re.MULTILINE)
    assert found, pattern
    return found.group(1)


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_the_scheduler_outlives_a_start_in_progress(env: str) -> None:
    scheduler = rendered(env)[("Deployment", "horizon-scheduler")]
    tick = float(_scheduler_source("entrypoints/scheduler.py", r"^TICK_SECONDS = ([\d.]+)$"))
    start = float(_scheduler_source("core/schedules.py", r"^START_TIMEOUT = timedelta\(seconds=(\d+)\)"))

    grace = re.search(r"terminationGracePeriodSeconds: (\d+)", scheduler)
    assert grace
    assert int(grace.group(1)) >= start + 30 and int(grace.group(1)) > tick  # and 30 s to write the results


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_the_scheduler_is_ready_when_a_tick_has_worked(env: str) -> None:
    name = _scheduler_source("entrypoints/scheduler.py", r'^READY_FILE = Path\(tempfile.gettempdir\(\)\) / "([\w-]+)"')

    assert f'command: ["test", "-f", "/tmp/{name}"]' in rendered(env)[("Deployment", "horizon-scheduler")]


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_migrations_run_as_a_pre_upgrade_hook_with_the_migration_role(env: str) -> None:
    manifests = rendered(env)
    job = manifests[("Job", "horizon-migrations")]

    assert re.search(r'helm.sh/hook: "?pre-install,pre-upgrade"?', job)
    assert re.search(r'helm.sh/hook-delete-policy: "?before-hook-creation,hook-succeeded"?', job)
    assert "alembic upgrade head" in job
    assert "python -m horizon.entrypoints.clickhouse_migrate" in job
    api_image = re.search(r"^\s+image: (\S+)$", manifests[("Deployment", "horizon-api")], re.MULTILINE)
    assert api_image and f"image: {api_image.group(1)}" in job  # the same build as the api
    if env in DEPLOYED:
        assert re.search(r"secretRef:\n\s+name: horizon-migrations", job)


@pytest.mark.parametrize("env", DEPLOYED)
def test_no_runtime_pod_mounts_the_migration_secret(env: str) -> None:
    for (kind, name), text in rendered(env).items():
        if kind == "Deployment":
            assert "horizon-migrations" not in text, name


def test_preview_runs_on_local_defaults() -> None:
    assert _rendered_limits(rendered("preview")[("Deployment", "horizon-api")]) == {}


def test_preview_reads_the_service_addresses_of_its_workflow_check() -> None:
    manifests = rendered("preview")

    deployments = [("Deployment", f"horizon-{role}") for role in ("api", "worker", "scheduler")]
    for kind, resource in (*deployments, ("Job", "horizon-migrations")):
        assert re.search(
            r"envFrom:\s*\n\s*- configMapRef:\s*\n\s*name: horizon-services", manifests[(kind, resource)]
        ), resource


@pytest.mark.parametrize("env", ["dev", "staging", "production"])
def test_the_api_and_every_worker_get_the_name_of_tenant_keys(env: str) -> None:
    documents = rendered(env)
    pattern = f'- name: HORIZON_TENANT_KEY_PATTERN\n              value: "alias/horizon-{env}-tenant-{{tenant_id}}"'
    pods = {name: text for (kind, name), text in documents.items() if kind == "Deployment"}
    containers = {name: text.count("- name: HORIZON_ENVIRONMENT") for name, text in pods.items()}
    given = {name: text.count(pattern) for name, text in pods.items()}

    assert {name for name, count in given.items() if count} == {name for name in pods if not name.endswith("web")}
    assert all(given[name] == containers[name] for name in given if given[name])
