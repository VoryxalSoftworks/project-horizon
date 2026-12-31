"""The internal admin console's images and deployment (issue #571, ADR-0031): in no other image, off until an environment
turns it on, without any address, with its own credential only, and reaching three things, or four with ClickHouse.

Renders the chart as test_helm_values.py does, for every environment. Standard library and pytest only. The tests that
render skip where helm is not installed, unless HORIZON_REQUIRE_HELM is set (the CI infra job sets it). What is in the
built images: infra/scripts/console-images.sh, in the CI `preview` job.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from test_helm_values import DEPLOYED, ENVIRONMENTS, HELM, ROOT, _egress, _render, _requests, rendered

DOCKER = ROOT / "infra/docker"
NAME = "horizon-console"
EVERY = ("preview", *DEPLOYED)
ISSUER = "https://id.example.com/realms/horizon-platform"
# What a person adds to turn it on (docs/04-operations/admin-console.md §2), and a collector that preview has not.
ON = (
    "--set=console.enabled=true",
    f"--set=console.signIn.issuer={ISSUER}",
    "--set=console.telemetry.endpoint=http://collector.observability:4318",
    "--set=console.network.destinations.identityProvider.cidrs={10.30.1.7/32}",
    "--set=console.network.destinations.collector.cidrs={10.30.0.0/16}",
)
# And what lets it show the numbers of a support access (ADR-0034): an address, and no credential.
NUMBERS = (
    "--set=console.numbers.url=https://clickhouse.example.com:8443",
    "--set=console.numbers.database=horizon_cell",
    "--set=console.network.destinations.clickhouse.cidrs={10.30.0.0/16}",
)
OFF = ("--set=console.enabled=false",)
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not installed (the CI infra job runs these)")


# --------------------------------------------------------------------------- the images


def _ignored(file: Path, path: str) -> bool:
    """Whether an ignore file keeps `path` out of the build. The last line that matches it, or a folder above, decides."""
    ignored = False
    for line in file.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        pattern = re.escape(line.lstrip("!")).replace(r"\*\*/", "(.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
        if re.fullmatch(f"{pattern}(/.*)?", path):
            ignored = not line.startswith("!")
    return ignored


SHARED = ROOT / ".dockerignore"
SERVICE = DOCKER / "console.Dockerfile.dockerignore"
APP = DOCKER / "console-web.Dockerfile.dockerignore"


@pytest.mark.parametrize(
    ("path", "seen_by"),
    [
        ("backend/src/horizon_console/app.py", {SERVICE}),
        ("backend/src/horizon/core/settings.py", {SHARED, SERVICE}),
        ("backend/src/horizon_gateway/app.py", {SHARED}),
        ("backend/migrations/env.py", {SHARED}),
        ("backend/tests/conftest.py", set()),
        ("apps/console/src/main.tsx", {APP}),
        ("apps/web/src/main.tsx", {SHARED}),
        ("packages/web-kit/package.json", {SHARED, APP}),
        ("apps/console/node_modules/x/index.js", set()),
        ("api/console.openapi.yaml", set()),
        (".env", set()),
        ("backend/.env", set()),
    ],
)
def test_only_the_consoles_images_see_its_code(path: str, seen_by: set[Path]) -> None:
    assert {file for file in (SHARED, SERVICE, APP) if not _ignored(file, path)} == seen_by


def test_each_of_its_images_has_an_ignore_file_and_runs_nothing_else() -> None:
    assert {file.name for file in DOCKER.glob("*.dockerignore")} == {SERVICE.name, APP.name}
    service = (DOCKER / "console.Dockerfile").read_text(encoding="utf-8")
    app = (DOCKER / "console-web.Dockerfile").read_text(encoding="utf-8")

    assert '"horizon_console.app:app", "--host", "127.0.0.1", "--port", "8000"' in service  # nginx is the only way to it
    assert "USER 10001" in service and "uv sync --locked --no-dev" in service
    assert "proxy_pass http://127.0.0.1:8000;" in (DOCKER / "console-web/nginx.conf").read_text(encoding="utf-8")
    copied = [source for line in re.findall(r"^COPY (?!--from)(.+) \S+$", app, re.MULTILINE) for source in line.split()]
    assert copied and all(not _ignored(APP, source) or source in {"apps/console", "packages/web-kit"} for source in copied)


# --------------------------------------------------------------------------- on and off


def _of_the_console(manifests: dict[tuple[str, str], str]) -> set[tuple[str, str]]:
    return {key for key, text in manifests.items() if "console" in key[1] or "horizon-console" in text}


@needs_helm
@pytest.mark.parametrize("env", EVERY)
def test_an_environment_turns_it_on(env: str) -> None:
    assert _of_the_console(rendered(env, *OFF)) == set()
    assert _of_the_console(rendered(env, *ON)) == {
        ("ConfigMap", NAME),
        ("Deployment", NAME),
        ("NetworkPolicy", NAME),
        ("ServiceAccount", NAME),
    }


@needs_helm
def test_it_is_on_in_preview_only() -> None:
    assert {env for env in EVERY if _of_the_console(rendered(env))} == {"preview"}


@needs_helm
def test_the_rest_of_the_release_is_the_same_with_it_and_without() -> None:
    on, off = rendered("production", *ON), rendered("production", *OFF)

    assert {key: text for key, text in on.items() if key not in _of_the_console(on)} == off


@needs_helm
@pytest.mark.parametrize("env", DEPLOYED)
@pytest.mark.parametrize(
    ("missing", "message"),
    [
        ("--set=console.image.digest=", "console.image.digest"),
        ("--set=console.webImage.digest=", "console.webImage.digest"),
        ("--set=console.signIn.issuer=", "console.signIn.issuer"),
        ("--set=console.signIn.issuer=http://id.example.com/realms/horizon-platform", "console.signIn.issuer must be https"),
        ("--set=console.signIn.issuer=https://id.example.com/realms/horizon", "never the customers' realm"),
        ("--set=console.signIn.jwksUrl=http://id.example.com/certs", "console.signIn.jwksUrl must be https"),
        ("--set=console.network.destinations.postgres.cidrs=null", "destinations.postgres.cidrs is required"),
        ("--set=console.network.destinations.identityProvider.cidrs=null", "identityProvider.cidrs is required"),
        ("--set=console.network.destinations.identityProvider.cidrs={10.0.0.0/16}", "single addresses"),
    ],
)
def test_a_deployed_console_that_lacks_a_value_does_not_render(env: str, missing: str, message: str) -> None:
    result = _render(env, *ON, missing)

    assert result.returncode != 0
    assert message in result.stderr


@needs_helm
@pytest.mark.parametrize("value", ("https://*.example.com", "https://a.example.com; script-src *", "https://$host"))
def test_an_issuer_that_would_widen_the_security_policy_does_not_render(value: str) -> None:
    result = _render("dev", *ON, f"--set-string=console.signIn.issuer={value}")

    assert result.returncode != 0
    assert "console.signIn.issuer" in result.stderr


@needs_helm
def test_it_does_not_fit_sandbox_until_the_budget_has_room() -> None:
    """Remove this when it does: test_helm_values.py keeps the release within the budget."""
    doc = (ROOT / "docs/01-architecture/13-hosting-substrates-and-sandbox.md").read_text(encoding="utf-8")
    row = re.search(r"^\| Horizon `api`.*?\| 1 each \| ([\d.]+) \| ([\d.]+) GiB \|", doc, re.MULTILINE)
    assert row
    pods = [text for (kind, _), text in rendered("sandbox", *ON).items() if kind == "Deployment"]
    cpu, memory = (sum(values) for values in zip(*(_requests(text) for text in pods), strict=True))

    assert cpu > float(row.group(1)) or memory > float(row.group(2))


# --------------------------------------------------------------------------- no address


@needs_helm
@pytest.mark.parametrize("env", EVERY)
@pytest.mark.parametrize("switch", (ON, OFF), ids=("on", "off"))
def test_no_environment_gives_the_console_an_address(env: str, switch: tuple[str, ...]) -> None:
    manifests = rendered(env, *switch)

    kinds = {kind for kind, _ in manifests}
    assert not {kind for kind in kinds if kind in {"Ingress", "Gateway", "VirtualService"} or kind.endswith("Route")}
    services = {name: text for (kind, name), text in manifests.items() if kind == "Service"}
    assert set(services) == {"horizon-api", "horizon-web"}
    for name, text in services.items():
        selected = re.findall(r"app.kubernetes.io/name: (\S+)", text[text.index("\nspec:") :])
        assert selected == [name]
        assert not re.search(r"NodePort|nodePort|LoadBalancer|externalIPs|ExternalName", text), name
    for text in manifests.values():
        assert "hostPort" not in text and "hostNetwork" not in text


@needs_helm
@pytest.mark.parametrize(
    "value",
    (
        "service.type=LoadBalancer",
        "ingress.enabled=true",
        "hostNetwork=true",
        "envFrom[0].secretRef.name=horizon-api",
        "network.destinations.cache.cidrs={10.30.0.0/16}",
        "network.destinations.postgres.cidrs={0.0.0.0/0}",
        "signIn.objectStore=https://lake.example.com",
    ),
)
def test_an_unknown_value_does_not_render(value: str) -> None:
    result = _render("production", *ON, f"--set=console.{value}")

    assert result.returncode != 0
    assert "schema" in result.stderr


# Every file of infra/ that says "console", and why that is no way in.
NAMES_IT = {
    *(f"infra/docker/{name}" for name in ("console.Dockerfile", SERVICE.name, "console-web.Dockerfile", APP.name)),
    "infra/docker/console-web/nginx.conf",
    *(f"infra/environments/{env}/console.values.yaml" for env in EVERY),
    "infra/environments/preview/workflow.yaml",  # its Secret, below
    "infra/helm/README.md",
    "infra/helm/horizon/Chart.yaml",
    "infra/helm/horizon/values.yaml",
    "infra/helm/horizon/templates/_origins.tpl",
    *(f"infra/helm/horizon/charts/console/{name}" for name in ("Chart.yaml", "values.yaml", "values.schema.json")),
    *(f"infra/helm/horizon/charts/console/templates/{name}.yaml" for name in ("configmap", "deployment", "networkpolicy")),
    "infra/keycloak/README.md",
    "infra/keycloak/horizon-platform-realm.json",
    "infra/scripts/console-images.sh",
    "infra/scripts/preview-images.sh",
    "infra/scripts/preview-workflow.sh",
    "infra/scripts/smoke.sh",
    # Another console: MinIO's, or the cloud provider's.
    "infra/docker/compose.yaml",
    "infra/terraform/bootstrap/oci/main.tf",
    "infra/terraform/bootstrap/oci/variables.tf",
    "infra/terraform/modules/oci-compact-environment/audit.tf",
    "infra/terraform/modules/oci-compact-environment/lake.tf",
}


def test_nothing_else_in_infra_names_the_console() -> None:
    """A gateway route, a listener or a proxy that names it would be a way in: add no file above for one."""
    naming = set()
    for path in (ROOT / "infra").rglob("*"):
        if not path.is_file() or ".terraform" in path.parts or path.suffix in {".tfvars", ".tfstate", ".pem", ".key"}:
            continue
        if re.search(r"\bconsole\b|_console", path.read_text(encoding="utf-8", errors="replace"), re.IGNORECASE):
            naming.add(path.relative_to(ROOT).as_posix())

    assert naming == NAMES_IT


def test_preview_adds_only_a_secret_for_it() -> None:
    text = (ENVIRONMENTS / "preview/workflow.yaml").read_text(encoding="utf-8")
    kinds = [re.findall(r"^kind: (\w+)", part, re.MULTILINE) for part in text.split("\n---\n") if "console" in part]

    assert kinds == [["Secret"]]


# --------------------------------------------------------------------------- what it holds and reaches


def _containers(deployment: str) -> dict[str, str]:
    """Each container's text, by name."""
    text = deployment[deployment.index("      containers:") : deployment.index("      volumes:")]
    parts = re.split(r"^        - name: (\S+)$", text, flags=re.MULTILINE)[1:]
    return dict(zip(parts[::2], parts[1::2], strict=True))


GIVEN = {
    "HORIZON_ENVIRONMENT",
    "HORIZON_OTLP_ENDPOINT",
    "HORIZON_PG_POOL_MAX_OVERFLOW",
    "HORIZON_PG_POOL_SIZE",
    "HORIZON_PG_USER",
    "HORIZON_PLATFORM_OIDC_ISSUER",
}
FROM_ITS_SECRET = {
    "HORIZON_PG_DATABASE": "true",  # optional
    "HORIZON_PG_HOST": "false",
    "HORIZON_PG_PASSWORD": "false",
    "HORIZON_PG_PORT": "true",
}


@needs_helm
@pytest.mark.parametrize("env", DEPLOYED)
def test_the_console_gets_these_settings_and_no_other(env: str) -> None:
    deployment = rendered(env, *ON)[("Deployment", NAME)]
    containers = _containers(deployment)
    assert set(containers) == {"web", "service"}
    assert not re.search(r"\benv:|envFrom|secret", containers["web"])  # nginx has no credential and no setting

    service = containers["service"]
    given = dict(re.findall(r'- name: (HORIZON_\w+)\n\s+value: "?([^"\n]*)"?$', service, re.MULTILINE))
    assert set(given) == GIVEN
    assert (given["HORIZON_ENVIRONMENT"], given["HORIZON_PG_USER"]) == (env, "console_rt")
    assert given["HORIZON_PLATFORM_OIDC_ISSUER"] == ISSUER
    secrets = re.findall(
        r"- name: (\w+)\n\s+valueFrom:\n\s+secretKeyRef: \{ name: (\S+), key: (\w+), optional: (\w+) \}", service
    )
    assert {key: optional for name, _, key, optional in secrets if name == key} == FROM_ITS_SECRET
    assert {secret for _, secret, _, _ in secrets} == {NAME}
    # Nothing else, by any other way.
    assert len(re.findall(r"^            - name: ", service, re.MULTILINE)) == len(GIVEN) + len(FROM_ITS_SECRET)
    assert deployment.count("secretKeyRef") == len(FROM_ITS_SECRET) == deployment.count("valueFrom")
    assert "envFrom" not in deployment and "secretName" not in deployment and "enableServiceLinks: false" in deployment
    assert "automountServiceAccountToken: false" in deployment and f"serviceAccountName: {NAME}\n" in deployment


def test_its_settings_are_settings_of_the_code() -> None:
    source = (ROOT / "backend/src/horizon/core/settings.py").read_text(encoding="utf-8")
    known = {f"HORIZON_{name.upper()}" for name in re.findall(r"^    (\w+): ", source, re.MULTILINE)}

    assert GIVEN | set(FROM_ITS_SECRET) | {"HORIZON_PLATFORM_OIDC_JWKS_URL", "HORIZON_SUPPORT_CH_URL", "HORIZON_CH_DATABASE"} <= known


@needs_helm
def test_one_issuer_feeds_the_service_the_app_and_the_security_policy() -> None:
    manifests = rendered("production", *ON)

    config = manifests[("ConfigMap", NAME)]
    assert f'{{"issuer":"{ISSUER}"}}' in config
    assert 'set $csp_identity_provider "https://id.example.com";' in config and 'set $csp_object_store "";' in config
    assert ISSUER in manifests[("Deployment", NAME)]


@needs_helm
@pytest.mark.parametrize("env", EVERY)
def test_the_console_reaches_three_things(env: str) -> None:
    policy = rendered(env, *ON)[("NetworkPolicy", NAME)]

    assert "policyTypes: [Ingress, Egress]" in policy and "ingress:" not in policy  # nothing connects to it
    assert f"podSelector:\n    matchLabels:\n      app.kubernetes.io/name: {NAME}\n" in policy
    egress = _egress(policy)
    assert set(egress) == {"DNS", "postgres", "identityProvider", "collector"}
    assert egress["DNS"] == ([], [53, 53]) and policy.count("k8s-app: kube-dns") == 1
    assert egress["postgres"][1] == [5432] and egress["collector"][1] == [4318]
    assert egress["identityProvider"] == (["10.30.1.7/32"], [8080 if env == "preview" else 443])
    assert policy.count("- to:") == len(egress)


@needs_helm
def test_a_destination_without_an_address_is_refused_not_opened() -> None:
    policy = rendered("production", *ON, "--set=console.network.destinations.collector.cidrs=null")

    assert "collector" not in _egress(policy[("NetworkPolicy", NAME)])


@needs_helm
@pytest.mark.parametrize("env", DEPLOYED)
def test_with_an_address_of_clickhouse_it_reaches_a_fourth_thing_and_holds_no_more(env: str) -> None:
    without, manifests = rendered(env, *ON), rendered(env, *ON, *NUMBERS)

    service = _containers(manifests[("Deployment", NAME)])["service"]
    before = _containers(without[("Deployment", NAME)])["service"]
    added = [line.strip() for line in service.splitlines() if line not in before.splitlines()]
    assert added == [
        "- name: HORIZON_SUPPORT_CH_URL",
        'value: "https://clickhouse.example.com:8443"',
        "- name: HORIZON_CH_DATABASE",
        'value: "horizon_cell"',
    ]
    assert service.count("secretKeyRef") == before.count("secretKeyRef")
    egress = _egress(manifests[("NetworkPolicy", NAME)])
    assert egress.pop("clickhouse") == (["10.30.0.0/16"], [8443])
    assert egress == _egress(without[("NetworkPolicy", NAME)])


@needs_helm
@pytest.mark.parametrize(
    ("switches", "message"),
    [
        (NUMBERS[:1], "destinations.clickhouse.cidrs is required"),
        (NUMBERS[2:], "name both or none"),
        (("--set=console.numbers.url=http://clickhouse.example.com:8123", NUMBERS[2]), "console.numbers.url must be https"),
        (("--set=console.numbers.url=https://user:word@clickhouse.example.com", NUMBERS[2]), "schema"),
    ],
)
def test_half_an_address_of_clickhouse_does_not_render(switches: tuple[str, ...], message: str) -> None:
    result = _render("production", *ON, *switches)

    assert result.returncode != 0
    assert message in result.stderr
