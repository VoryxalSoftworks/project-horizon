"""The `horizon` chart renders every runtime role and the migration job for every environment.

Renders the chart with helm, so it checks what a pod receives: each deployed environment gets every
`HORIZON_LIMITS_*` variable the settings read, as a plain integer (13-hosting-substrates-and-sandbox §5.3),
images pinned by digest, the sandbox requests within its capacity budget (§5.1), and migrations that run before
any pod changes, as the only role that holds the migration credentials (08-multi-tenancy-and-security §4.3).
Standard library and pytest only. Skips where helm is not installed, unless HORIZON_REQUIRE_HELM is set (the CI
infra job sets it).
"""

from __future__ import annotations

import functools
import ipaddress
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
IMAGES = (*(f"{role}.image" for role in ROLES), "console.image", "console.webImage")
DIGESTS = [f"--set={image}.digest=sha256:{str(i) * 64}" for i, image in enumerate(IMAGES, start=1)]

HELM = shutil.which("helm")
if HELM is None and os.environ.get("HORIZON_REQUIRE_HELM"):
    raise RuntimeError("helm is required here (HORIZON_REQUIRE_HELM is set) but not installed")
pytestmark = pytest.mark.skipif(HELM is None, reason="helm not installed (the CI infra job runs these)")


def values_files(env: str) -> list[str]:
    """The files `_deploy.yml` passes, in its order: the release's, then one per role."""
    return [str(ENVIRONMENTS / env / f"{name}.values.yaml") for name in ("horizon", *ROLES, "console")]


@functools.lru_cache(maxsize=None)  # the charts do not change while the tests run, and many ask for the same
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
        if not re.sub(r"^\s*(#.*)?$", "", document, flags=re.MULTILINE).strip():
            continue  # comments only
        # One written in another style would be missed by every test here, those that look for what must not be there too.
        assert kind and name, f"a document that these tests cannot read:\n{document}"
        key = (kind.group(1), name.group(1))
        assert key not in documents, key
        documents[key] = document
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
    """What a Deployment asks for, all its replicas together."""
    pairs = re.findall(r"requests:\n\s+cpu: (\S+)\n\s+memory: (\S+)", manifest)
    replicas = re.search(r"^  replicas: (\d+)$", manifest, re.MULTILINE)
    assert replicas and pairs
    count = int(replicas.group(1))
    return count * sum(_cpu(c) for c, _ in pairs), count * sum(_gib(m) for _, m in pairs)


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


def mounted_files(manifests: dict[tuple[str, str], str], name: str = "horizon-web") -> dict[str, str]:
    """What the pod of an app mounts from its ConfigMap: path in the container → text."""
    config, deployment = manifests[("ConfigMap", name)], manifests[("Deployment", name)]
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


@pytest.mark.parametrize("role", ("api", "scheduler"))  # both start forecast runs, held to the same caps
@pytest.mark.parametrize("env", DEPLOYED)
def test_every_deployed_environment_renders_every_limit_as_an_integer(env: str, role: str) -> None:
    limits = _rendered_limits(rendered(env)[("Deployment", f"horizon-{role}")])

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
    row = re.search(
        r"^\| Horizon `api`.*?\| 1 each \| ([\d.]+) \| ([\d.]+) GiB \|",
        doc,
        re.MULTILINE,
    )
    assert row, "the Horizon row of the capacity budget (§5.1)"
    cpu_budget, memory_budget = float(row.group(1)), float(row.group(2))
    manifests = rendered("sandbox")

    pods = [text for (kind, _), text in manifests.items() if kind == "Deployment"]
    cpu, memory = (sum(values) for values in zip(*(_requests(text) for text in pods), strict=True))

    assert round(cpu, 3) <= cpu_budget, cpu
    assert round(memory, 3) <= memory_budget, memory


@pytest.mark.parametrize("env", DEPLOYED)
def test_the_compute_worker_has_room_for_the_pretrained_model(env: str) -> None:
    """About 630 MB above what the other queues take (04-forecasting-engine §5)."""
    limits = {}
    for container in re.split(r"^        - name: ", rendered(env)[("Deployment", "horizon-worker")], flags=re.MULTILINE):
        queue = re.search(r'- "--task-queue"\n\s+- "([\w-]+)"', container)
        limit = re.search(r"limits:\n\s+memory: (\S+)", container)
        if queue and limit:
            limits[queue.group(1)] = _gib(limit.group(1))
    assert limits["horizon-forecast-compute"] >= limits["horizon-forecast"] + 1


def test_the_budget_table_adds_up() -> None:
    doc = (ROOT / "docs/01-architecture/13-hosting-substrates-and-sandbox.md").read_text(encoding="utf-8")
    section = doc[doc.index("### 5.1 Capacity budget") : doc.index("### 5.2")]
    allocatable = re.search(r"About ([\d.]+) vCPU and ([\d.]+) GiB of that is allocatable", section)
    rows = re.findall(r"^\| (.+?) \| .+? \| ([\d.]+) \| ([\d.]+) GiB \|", section, re.MULTILINE)
    total = re.search(
        r"^\| \*\*Total\*\* \| +\| \*\*([\d.]+)\*\* \| \*\*([\d.]+) GiB\*\* \|",
        section,
        re.MULTILINE,
    )
    assert allocatable and total and len(rows) == 11, rows

    for index, column in enumerate((1, 2), start=1):
        said = float(total.group(index))
        assert round(sum(float(row[column]) for row in rows), 3) == said
        assert said <= round(0.8 * float(allocatable.group(index)), 3)


# What each worker of its own is and holds (08-multi-tenancy-and-security §4.3, docs/04-operations/workers.md §2).
DEDICATED = {
    "horizon-worker-default": ("horizon-default", "horizon-worker-default"),
    "horizon-worker-billing": ("horizon-billing", "horizon-worker-billing"),
    "horizon-worker-audit": ("horizon-audit", "horizon-worker-audit"),
    "horizon-worker-notifications": (
        "horizon-notifications",
        "horizon-worker-notifications",
    ),
    "horizon-worker-webhooks": ("horizon-webhooks", "horizon-worker-webhooks"),
    "horizon-worker-identity": ("horizon-identity", "horizon-worker-identity"),
    "horizon-worker-projection": ("horizon-projection-load", "horizon-worker"),
}
# With an identity and a network policy of their own, where an environment turns them on: test_console_deployment.py and
# test_provisioner_deployment.py.
ON_IN_PREVIEW = {"horizon-console", "horizon-provisioner"}
SHARED = [
    "horizon-ingest",
    "horizon-forecast",
    "horizon-forecast-compute",
    "horizon-forecast-export",
]


def _workers(manifests: dict[tuple[str, str], str]) -> dict[str, str]:
    return {
        name: text
        for (kind, name), text in manifests.items()
        if kind == "Deployment" and name.startswith("horizon-worker")
    }


def _queues(manifest: str) -> list[str]:
    return re.findall(r'- "--task-queue"\n\s+- "([\w-]+)"', manifest)


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_every_queue_has_exactly_one_worker(env: str) -> None:
    workers = _workers(rendered(env))

    # That these are the queues of the code: backend/tests/test_preview_manifest.py.
    assert {name: _queues(text) for name, text in workers.items()} == {
        "horizon-worker": SHARED,
        **{name: [queue] for name, (queue, _) in DEDICATED.items()},
    }


@pytest.mark.parametrize("env", DEPLOYED)
def test_each_worker_has_its_own_secret_and_no_other(env: str) -> None:
    workers = _workers(rendered(env))

    for name, text in workers.items():
        secret = DEDICATED[name][1] if name in DEDICATED else "horizon-worker"
        assert re.findall(r"(\w+Ref):\n\s+name: (\S+)", text) == [("secretRef", secret)] * len(_queues(text)), name
        assert "valueFrom" not in text and "secretName" not in text, name
    secrets = [secret for name, (_, secret) in DEDICATED.items() if name != "horizon-worker-projection"]
    assert len(set(secrets)) == len(secrets) and "horizon-worker" not in secrets


@pytest.mark.parametrize("env", DEPLOYED)
def test_a_deployed_worker_without_its_secret_does_not_render(env: str) -> None:
    result = _render(env, "--set=worker.dedicated.audit.secret=")

    assert result.returncode != 0
    assert "worker.dedicated.audit.secret must name the worker's Secret" in result.stderr


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_each_worker_of_its_own_has_an_identity_of_its_own(env: str) -> None:
    manifests = rendered(env)

    for name in DEDICATED:
        assert "automountServiceAccountToken: false" in manifests[("ServiceAccount", name)]
        assert f"serviceAccountName: {name}\n" in manifests[("Deployment", name)]
    accounts = {name for kind, name in manifests if kind == "ServiceAccount"}
    assert accounts == set(DEDICATED) | {"horizon-migrations"} | (ON_IN_PREVIEW if env == "preview" else set())


# What each worker of its own reaches besides DNS and what all of them need (docs/04-operations/workers.md §3).
ALL_REACH = {"postgres", "temporal", "keyService", "collector"}
ALSO_REACH = {
    "default": set[str](),
    "billing": {"objectStore", "clickhouse"},
    "audit": {"objectStore"},
    "notifications": {"mail"},
    "webhooks": {"any public address"},
    "identity": {"identityProvider"},
    "projection": {"objectStore", "clickhouse"},
}


def _egress(manifest: str) -> dict[str, tuple[list[str], list[int]]]:
    """What a NetworkPolicy lets out: the comment that names each rule → its address ranges and its ports."""
    rules = re.split(r"^    # (.+)$", manifest[manifest.index("  egress:") :], flags=re.MULTILINE)[1:]
    return {
        name: (re.findall(r"cidr: ([\d./]+)", rule), [int(port) for port in re.findall(r"port: (\d+)", rule)])
        for name, rule in zip(rules[::2], rules[1::2], strict=True)
    }


# A preview without a collector and with its key service in the process, as an environment with every address.
EVERY_ADDRESS = [
    f"--set=worker.network.destinations.{name}.cidrs={{192.168.7.{last}/32}}"
    for last, name in enumerate(("collector", "keyService", "objectStore", "identityProvider"), start=1)
]


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_a_worker_reaches_what_it_needs_and_nothing_else(env: str) -> None:
    manifests = rendered(env, *EVERY_ADDRESS)

    # Policies add up: one more, on every pod, would open what these close.
    policies = {name for kind, name in manifests if kind == "NetworkPolicy"}
    assert policies == set(DEDICATED) | (ON_IN_PREVIEW if env == "preview" else set())
    for name in DEDICATED:
        text = manifests[("NetworkPolicy", name)]
        assert "policyTypes: [Ingress, Egress]" in text and "ingress:" not in text  # nothing connects to a worker
        assert f"podSelector:\n    matchLabels:\n      app.kubernetes.io/name: {name}\n" in text
        egress = _egress(text)
        assert set(egress) == {"DNS"} | ALL_REACH | ALSO_REACH[name.removeprefix("horizon-worker-")], name
        assert egress["DNS"] == ([], [53, 53]) and text.count("k8s-app: kube-dns") == 1
        assert all(ranges and len(ports) == 1 for rule, (ranges, ports) in egress.items() if rule != "DNS"), name


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_only_the_webhooks_worker_reaches_the_internet(env: str) -> None:
    manifests = rendered(env)
    for name in DEDICATED:
        for rule, (ranges, ports) in _egress(manifests[("NetworkPolicy", name)]).items():
            public = [each for each in ranges if not ipaddress.ip_network(each).is_private]
            if rule == "any public address":
                assert (name, public, ports) == ("horizon-worker-webhooks", ["0.0.0.0/0"], [443])
            elif rule == "mail":
                assert name == "horizon-worker-notifications" and ports in ([587], [1025])
            else:
                assert public == [], (name, rule)


def test_the_webhooks_worker_reaches_no_private_address_on_the_port_of_https() -> None:
    policy = rendered("production")[("NetworkPolicy", "horizon-worker-webhooks")]
    left_out = [ipaddress.ip_network(each) for each in re.findall(r"^\s+- ([\d.]+/\d+)", policy, re.MULTILINE)]

    # One address of each range that horizon.modules.webhooks.domain.targets refuses, and of our own networks.
    for address in (
        "0.0.0.1", "10.30.0.1", "10.96.0.1", "10.244.0.1", "100.64.0.1", "127.0.0.1", "169.254.169.254",
        "169.254.170.23", "172.16.0.1", "172.31.255.255", "192.0.0.1", "192.0.2.1", "192.168.0.1", "198.18.0.1",
        "198.51.100.1", "203.0.113.1", "224.0.0.1", "240.0.0.1", "255.255.255.255",
    ):  # fmt: skip
        assert any(ipaddress.ip_address(address) in network for network in left_out), address
    for address in ("1.1.1.1", "8.8.8.8"):
        assert not any(ipaddress.ip_address(address) in network for network in left_out), address
    private_https = [
        each for ranges, ports in _egress(policy).values() if ports == [443] for each in ranges if each != "0.0.0.0/0"
    ]
    assert private_https == []


@pytest.mark.parametrize("env", DEPLOYED)
def test_no_worker_reaches_a_whole_private_network_on_the_port_of_https(env: str) -> None:
    for name in DEDICATED:
        for rule, (ranges, ports) in _egress(rendered(env)[("NetworkPolicy", name)]).items():
            if 443 in ports and rule != "any public address":
                assert all(ipaddress.ip_network(each).num_addresses <= 16 for each in ranges), (name, rule)


def test_a_destination_without_an_address_is_refused() -> None:
    unset = "--set=worker.network.destinations.postgres.cidrs=null"

    assert "postgres" not in _egress(rendered("dev", unset)[("NetworkPolicy", "horizon-worker-default")])


@pytest.mark.parametrize("env", ("dev", "staging", "production"))
def test_a_service_of_the_vpc_is_looked_for_in_that_vpc(env: str) -> None:
    source = (ROOT / f"infra/terraform/envs/{env}/main.tf").read_text(encoding="utf-8")
    vpc = re.search(r'^\s+vpc_cidr\s+= "([\d./]+)"', source, re.MULTILINE)
    assert vpc

    egress = _egress(rendered(env)[("NetworkPolicy", "horizon-worker-billing")])
    assert {rule: ranges for rule, (ranges, _) in egress.items() if rule != "DNS"} == {
        rule: [vpc.group(1)] for rule in ("postgres", "temporal", "collector", "clickhouse")
    }


def test_the_network_plugin_on_aws_enforces_the_policies() -> None:
    source = (ROOT / "infra/terraform/modules/aws-environment/main.tf").read_text(encoding="utf-8")

    assert re.search(r'vpc-cni = \{[^}]*jsonencode\(\{ enableNetworkPolicy = "true" \}\)', source)


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_a_deployment_selects_its_own_pods_only(env: str) -> None:
    names = [
        re.findall(r"app.kubernetes.io/name: (\S+)", text)
        for (kind, _), text in rendered(env).items()
        if kind == "Deployment"
    ]

    assert all(len(set(found)) == 1 for found in names)
    assert len({found[0] for found in names}) == len(names)


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_a_worker_is_ready_when_it_says_so(env: str) -> None:
    source = (ROOT / "backend/src/horizon/entrypoints/worker.py").read_text(encoding="utf-8")
    assert 'Path(tempfile.gettempdir()) / f"horizon-worker-ready-{task_queue}"' in source

    for name, text in _workers(rendered(env)).items():
        probed = re.findall(r'command: \["test", "-f", "/tmp/horizon-worker-ready-([\w-]+)"\]', text)
        assert probed == _queues(text), name


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_old_and_new_workers_of_a_queue_of_its_own_never_run_together(env: str) -> None:
    for name, text in _workers(rendered(env)).items():
        assert ("strategy: { type: Recreate }" in text) == (name in DEDICATED), name


@pytest.mark.parametrize("env", ("staging", "production"))
def test_a_lost_node_leaves_a_worker_of_every_queue(env: str) -> None:
    for name, text in _workers(rendered(env)).items():
        replicas = re.search(r"^  replicas: (\d+)$", text, re.MULTILINE)
        assert replicas and int(replicas.group(1)) >= 2, name


@pytest.mark.parametrize("env", ("preview", *DEPLOYED))
def test_worker_pods_outlive_the_shutdown_window(env: str) -> None:
    for name, worker in _workers(rendered(env)).items():
        grace = re.search(r"terminationGracePeriodSeconds: (\d+)", worker)
        shutdown = re.search(r'- name: HORIZON_WORKER_SHUTDOWN_SECONDS\n\s+value: "(\d+)"', worker)
        assert grace and shutdown
        assert int(grace.group(1)) > int(shutdown.group(1)), name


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
    command = re.search(r"- >-\n((?:\s+(?:&& )?(?:python|alembic) .+\n)+)", job)
    assert command and [line.strip().removeprefix("&& ") for line in command.group(1).splitlines()] == [
        "python -m horizon.entrypoints.clickhouse_migrate --wait-for-inserts",  # a failure here migrates nothing
        "alembic upgrade head",
        # Where the provisioner is on, also the user with which a worker makes the users of its tenants.
        "python -m horizon.entrypoints.clickhouse_migrate" + (" --service-users" if env == "preview" else ""),
    ]
    assert command.group(1).count("&&") == 2
    api_image = re.search(r"^\s+image: (\S+)$", manifests[("Deployment", "horizon-api")], re.MULTILINE)
    assert api_image and f"image: {api_image.group(1)}" in job  # the same build as the api
    if env in DEPLOYED:
        assert re.search(r"secretRef:\n\s+name: horizon-migrations", job)


@pytest.mark.parametrize("env", DEPLOYED)
def test_the_migration_job_ends_before_the_deploy_gives_up(env: str) -> None:
    job = rendered(env)[("Job", "horizon-migrations")]
    source = (ROOT / "backend/src/horizon/core/clickhouse_inserts.py").read_text(encoding="utf-8")
    deploy = (ROOT / ".github/workflows/_deploy.yml").read_text(encoding="utf-8")
    deadline = re.search(r"activeDeadlineSeconds: (\d+)", job)
    wait = re.search(r"^WAIT_SECONDS = ([\d.]+)", source, re.MULTILINE)
    helm = re.search(r"--force-conflicts --atomic --wait --timeout (\d+)m", deploy)
    whole = re.search(r"^  deploy:\n(?:.*\n)*?    timeout-minutes: (\d+)$", deploy, re.MULTILINE)
    assert deadline and wait and helm and whole

    assert int(deadline.group(1)) - float(wait.group(1)) >= 300  # the migrations keep their own time
    assert int(deadline.group(1)) < int(helm.group(1)) * 60
    # The stop of two workers (2 minutes each), the Job, the rollout and its rollback, and 10 minutes for the rest.
    assert int(whole.group(1)) >= 4 + 3 * int(helm.group(1)) + 10


@pytest.mark.parametrize("env", DEPLOYED)
def test_no_runtime_pod_mounts_the_migration_secret(env: str) -> None:
    for (kind, name), text in rendered(env).items():
        if kind == "Deployment":
            assert "horizon-migrations" not in text, name


def test_preview_runs_on_local_defaults() -> None:
    assert _rendered_limits(rendered("preview")[("Deployment", "horizon-api")]) == {}


def test_preview_reads_the_service_addresses_of_its_workflow_check() -> None:
    manifests = rendered("preview")

    names = ["horizon-api", "horizon-scheduler", *_workers(manifests)]
    deployments = [("Deployment", name) for name in names]
    for kind, resource in (*deployments, ("Job", "horizon-migrations")):
        assert re.search(
            r"envFrom:\s*\n\s*- configMapRef:\s*\n\s*name: horizon-services",
            manifests[(kind, resource)],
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
