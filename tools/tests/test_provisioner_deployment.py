"""The deployment of the provisioner of tenants (issue #589, ADR-0031): off until an environment turns it on, with the
api's image, named settings and an identity of its own, closed to the network and reaching four things, never
ClickHouse (issue #608). And the identity of the migration job, which makes the ClickHouse user with which a worker makes
the users of its tenants.

Renders the chart as test_helm_values.py does, for every environment. Standard library and pytest only. The tests that
render skip where helm is not installed, unless HORIZON_REQUIRE_HELM is set (the CI infra job sets it). Its rights on AWS
are in test_tenant_keys.py. That the settings below are enough to start: backend/tests/entrypoints/test_provisioner.py.
"""

from __future__ import annotations

import re

import pytest
from test_helm_values import DEPLOYED, ENVIRONMENTS, HELM, ROOT, _egress, _render, _requests, rendered

NAME = "horizon-provisioner"
EVERY = ("preview", *DEPLOYED)
ON_AWS = ("dev", "staging", "production")
ISSUER = "https://id.example.com/realms/horizon"
ROLES = {name: f"arn:aws:iam::123456789012:role/horizon-synthetic-{name}" for name in ("provisioner", "migrations")}
DESTINATIONS = "provisioner.network.destinations"
# What a person adds to turn it on (docs/04-operations/provisioner.md §3), and a collector that preview has not.
ON = (
    "--set=provisioner.enabled=true",
    f"--set=provisioner.issuer={ISSUER}",
    *(f"--set={name}.roleArn={arn}" for name, arn in ROLES.items()),
    "--set=provisioner.telemetry.endpoint=http://collector.observability:4318",
    f"--set={DESTINATIONS}.identityProvider.cidrs={{10.30.1.7/32}}",
    f"--set={DESTINATIONS}.keyService.cidrs={{10.30.1.8/32,10.30.1.9/32}}",
    f"--set={DESTINATIONS}.collector.cidrs={{10.30.0.0/16}}",
)
OFF = ("--set=provisioner.enabled=false",)
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not installed (the CI infra job runs these)")


def _of_the_provisioner(manifests: dict[tuple[str, str], str]) -> set[tuple[str, str]]:
    return {key for key, text in manifests.items() if "provisioner" in key[1] or NAME in text}


def _source(path: str, pattern: str) -> str:
    found = re.search(pattern, (ROOT / "backend/src/horizon" / path).read_text(encoding="utf-8"), re.MULTILINE)
    assert found, pattern
    return found.group(1)


# --------------------------------------------------------------------------- on and off


@needs_helm
@pytest.mark.parametrize("env", EVERY)
def test_an_environment_turns_it_on(env: str) -> None:
    assert _of_the_provisioner(rendered(env, *OFF)) == set()
    assert _of_the_provisioner(rendered(env, *ON)) == {
        ("Deployment", NAME),
        ("NetworkPolicy", NAME),
        ("ServiceAccount", NAME),
    }


@needs_helm
def test_it_is_on_in_preview_only() -> None:
    assert {env for env in EVERY if _of_the_provisioner(rendered(env))} == {"preview"}


@needs_helm
def test_the_rest_of_the_release_is_the_same_with_it_and_without() -> None:
    role = f"--set=migrations.roleArn={ROLES['migrations']}"  # the migration job's own
    on, off = rendered("production", *ON), rendered("production", *OFF, role)

    # But for what the migration job is asked to make: the ClickHouse user with which a worker makes the tenants' users.
    job = ("Job", "horizon-migrations")
    asked = "python -m horizon.entrypoints.clickhouse_migrate --service-users\n"
    assert on[job].count(asked) == 1 and "--service-users" not in off[job]
    on[job] = on[job].replace(asked, asked.replace(" --service-users", ""))
    assert {key: text for key, text in on.items() if key not in _of_the_provisioner(on)} == off


@needs_helm
@pytest.mark.parametrize("env", ON_AWS)
@pytest.mark.parametrize(
    ("missing", "message"),
    [
        ("api.image.digest=", "image.digest is required"),
        ("provisioner.issuer=", "provisioner.issuer is required"),
        ("provisioner.issuer=http://id.example.com/realms/horizon", "provisioner.issuer must be https"),
        ("provisioner.issuer=https://id.example.com/realms/horizon-platform", "never the platform admins'"),
        ("provisioner.issuer=https://id.example.com;x/realms/horizon", "provisioner.issuer must be the realm's"),
        (f"{DESTINATIONS}.postgres.cidrs=null", "postgres.cidrs is required"),
        (f"{DESTINATIONS}.identityProvider.cidrs=null", "identityProvider.cidrs is required"),
        (f"{DESTINATIONS}.keyService.cidrs=null", "keyService.cidrs is required"),
        (f"{DESTINATIONS}.identityProvider.cidrs={{10.0.0.0/16}}", "single addresses"),
        (f"{DESTINATIONS}.keyService.cidrs={{10.0.0.0/16}}", "single addresses"),
        (f"{DESTINATIONS}.keyService.cidrs={{10.0.0.0/28}}", "single addresses"),
        (f"{DESTINATIONS}.postgres.port=6443", "single addresses"),  # the Kubernetes API's, on some clouds
        ("provisioner.roleArn=", "provisioner.roleArn is required"),
        ("migrations.roleArn=", "migrations.roleArn is required"),
    ],
)
def test_a_deployed_one_that_lacks_a_value_does_not_render(env: str, missing: str, message: str) -> None:
    result = _render(env, *ON, f"--set={missing}")

    assert result.returncode != 0
    assert message in result.stderr


@needs_helm
@pytest.mark.parametrize(
    "value",
    (
        "replicaCount=2",
        "envFrom[0].secretRef.name=horizon-api",
        "image.tag=other",
        "service.type=LoadBalancer",
        "network.destinations.cache.cidrs={10.30.0.0/16}",
        "network.destinations.clickhouse.cidrs={10.30.0.0/16}",
        "network.destinations.postgres.cidrs={0.0.0.0/0}",
        "roleArn=arn:aws:iam::123456789012:role/*",
    ),
)
def test_an_unknown_value_does_not_render(value: str) -> None:
    result = _render("production", *ON, f"--set=provisioner.{value}")

    assert result.returncode != 0
    assert "schema" in result.stderr


@needs_helm
def test_it_does_not_fit_sandbox_until_the_budget_has_room() -> None:
    """Remove this when it does: test_helm_values.py keeps the release within the budget."""
    doc = (ROOT / "docs/01-architecture/13-hosting-substrates-and-sandbox.md").read_text(encoding="utf-8")
    row = re.search(r"^\| Horizon `api`.*?\| 1 each \| ([\d.]+) \| ([\d.]+) GiB \|", doc, re.MULTILINE)
    assert row
    pods = [text for (kind, _), text in rendered("sandbox", *ON).items() if kind == "Deployment"]
    cpu, memory = (sum(values) for values in zip(*(_requests(text) for text in pods), strict=True))

    assert cpu > float(row.group(1)) or memory > float(row.group(2))


# --------------------------------------------------------------------------- what runs


@needs_helm
@pytest.mark.parametrize("env", EVERY)
def test_it_runs_the_apis_image(env: str) -> None:
    manifests = rendered(env, *ON)
    deployment = manifests[("Deployment", NAME)]

    assert 'command: ["python", "-m", "horizon.entrypoints.provisioner"]' in deployment
    image = re.compile(r"^\s+image: (\S+)$", re.MULTILINE)
    assert image.findall(deployment) == image.findall(manifests[("Deployment", "horizon-api")])
    assert deployment.count("        - name: provisioner\n") == 1 and "initContainers" not in deployment


@needs_helm
@pytest.mark.parametrize("env", EVERY)
def test_an_old_one_and_a_new_one_never_run_together(env: str) -> None:
    deployment = rendered(env, *ON)[("Deployment", NAME)]

    assert re.search(r"^  replicas: 1\b", deployment, re.MULTILINE)
    assert "strategy: { type: Recreate }" in deployment


@needs_helm
def test_the_grace_period_is_longer_than_an_attempt() -> None:
    attempt = _source("modules/tenancy/domain/tenant_requests.py", r"^ATTEMPT_TIMEOUT = timedelta\(minutes=(\d+)\)")
    deployment = rendered("production", *ON)[("Deployment", NAME)]

    grace = re.search(r"terminationGracePeriodSeconds: (\d+)", deployment)
    # And 30 s, the database's limit for a statement, to write how the attempt went.
    assert grace and int(grace.group(1)) >= int(attempt) * 60 + 30


@needs_helm
def test_it_is_ready_when_a_look_for_requests_has_worked() -> None:
    name = _source("entrypoints/provisioner.py", r'^READY_FILE = Path\(tempfile.gettempdir\(\)\) / "([\w-]+)"')
    deployment = rendered("production", *ON)[("Deployment", NAME)]

    assert f'command: ["test", "-f", "/tmp/{name}"]' in deployment
    assert "livenessProbe" not in deployment


# --------------------------------------------------------------------------- what it holds


GIVEN = {
    "HORIZON_ENVIRONMENT",
    "HORIZON_OIDC_ISSUER",
    "HORIZON_OTLP_ENDPOINT",
    "HORIZON_PG_POOL_MAX_OVERFLOW",
    "HORIZON_PG_POOL_SIZE",
    "HORIZON_PG_USER",
}
REQUIRED = {"HORIZON_PG_HOST", "HORIZON_PG_PASSWORD", "HORIZON_KEYCLOAK_PROVISIONER_SECRET"}
KEYS = {"HORIZON_KEY_SERVICE", "HORIZON_TENANT_KEY_POLICY"}
OPTIONAL = {
    "HORIZON_KMS_REGION",
    "HORIZON_PG_DATABASE",
    "HORIZON_PG_PORT",
}
FROM_ITS_SECRET = REQUIRED | KEYS | OPTIONAL


@needs_helm
@pytest.mark.parametrize("env", EVERY)
def test_it_gets_these_settings_and_no_other(env: str) -> None:
    deployment = rendered(env, *ON)[("Deployment", NAME)]

    given = dict(re.findall(r'- name: (HORIZON_\w+)\n\s+value: "?([^"\n]*)"?$', deployment, re.MULTILINE))
    assert set(given) == GIVEN | ({"HORIZON_TENANT_KEY_PATTERN"} if env in ON_AWS else set())
    assert (given["HORIZON_ENVIRONMENT"], given["HORIZON_PG_USER"]) == (env, "provision_rt")
    assert given["HORIZON_OIDC_ISSUER"] == ISSUER
    secrets = re.findall(
        r"- name: (\w+)\n\s+valueFrom:\n\s+secretKeyRef: \{ name: (\S+), key: (\w+), optional: (\w+) \}", deployment
    )
    assert {name for name, _, key, _ in secrets if name == key} == FROM_ITS_SECRET
    assert {secret for _, secret, _, _ in secrets} == {NAME}
    # Sandbox has no key service yet; preview's is in the process.
    may_lack = KEYS if env in {"sandbox", "preview"} else set()
    assert {name for name, _, _, optional in secrets if optional == "true"} == OPTIONAL | may_lack
    assert "HORIZON_CH" not in deployment  # neither ClickHouse's address nor the key of its passwords
    # Nothing else, by any other way.
    assert len(re.findall(r"^            - name: ", deployment, re.MULTILINE)) == len(given) + len(FROM_ITS_SECRET)
    assert deployment.count("secretKeyRef") == len(FROM_ITS_SECRET) == deployment.count("valueFrom")
    assert "envFrom" not in deployment and "secretName" not in deployment and "enableServiceLinks: false" in deployment


@needs_helm
@pytest.mark.parametrize("env", ON_AWS)
def test_it_names_tenants_keys_as_the_api_does(env: str) -> None:
    manifests = rendered(env, *ON)
    pattern = re.compile(r'- name: HORIZON_TENANT_KEY_PATTERN\n\s+value: "([^"]+)"')

    named = [pattern.findall(manifests[("Deployment", name)]) for name in (NAME, "horizon-api")]
    assert named == [[f"alias/horizon-{env}-tenant-{{tenant_id}}"]] * 2


@needs_helm
@pytest.mark.parametrize("env", ON_AWS)
def test_each_identity_names_its_own_role_on_aws(env: str) -> None:
    """The migration job's is made again at every deploy, so a role that somebody adds to it by hand is gone."""
    manifests = rendered(env, *ON)
    bound = {
        name: re.findall(r"^    eks\.amazonaws\.com/role-arn: (\S+)$", text, re.MULTILINE)
        for (kind, name), text in manifests.items()
        if "role-arn" in text
    }

    assert bound == {f"horizon-{name}": [arn] for name, arn in ROLES.items()}
    assert "role-arn" not in "".join(rendered("sandbox", *ON, *(f"--set={name}.roleArn=" for name in ROLES)).values())


@needs_helm
@pytest.mark.parametrize("env", DEPLOYED)
def test_no_other_pod_gets_its_secret_or_its_identity(env: str) -> None:
    manifests = rendered(env, *ON)

    assert "automountServiceAccountToken: false" in manifests[("ServiceAccount", NAME)]
    deployment = manifests[("Deployment", NAME)]
    assert f"serviceAccountName: {NAME}\n" in deployment and "automountServiceAccountToken: false" in deployment
    for (kind, name), text in manifests.items():
        if kind in {"Deployment", "Job"} and name != NAME:
            assert NAME not in text, name


def test_its_settings_are_settings_of_the_code() -> None:
    source = (ROOT / "backend/src/horizon/core/settings.py").read_text(encoding="utf-8")
    known = {f"HORIZON_{name.upper()}" for name in re.findall(r"^    (\w+): ", source, re.MULTILINE)}

    assert GIVEN | FROM_ITS_SECRET | {"HORIZON_TENANT_KEY_PATTERN"} <= known


def test_the_runbook_lists_the_keys_of_its_secret() -> None:
    runbook = (ROOT / "docs/04-operations/provisioner.md").read_text(encoding="utf-8")
    held = runbook[runbook.index("\n## 2.") : runbook.index("\n## 3.")]

    assert set(re.findall(r"`(HORIZON_\w+)`", held)) >= FROM_ITS_SECRET


def test_the_preview_secret_is_the_local_stacks_and_has_the_deployed_shape() -> None:
    text = (ENVIRONMENTS / "preview/workflow.yaml").read_text(encoding="utf-8")
    [secret] = [part for part in text.split("\n---\n") if f"  name: {NAME}\n" in part]
    values = dict(re.findall(r"^  (HORIZON_\w+): (.+)$", secret, re.MULTILINE))

    assert re.findall(r"^kind: (\w+)", secret, re.MULTILINE) == ["Secret"]
    assert set(values) == REQUIRED
    assert all("local" in values[name] for name in values if name.endswith(("PASSWORD", "SECRET")))


# --------------------------------------------------------------------------- what it reaches


@needs_helm
@pytest.mark.parametrize("env", EVERY)
def test_nothing_connects_to_it_and_it_reaches_four_things(env: str) -> None:
    manifests = rendered(env, *ON)
    policy = manifests[("NetworkPolicy", NAME)]

    assert "policyTypes: [Ingress, Egress]" in policy and "ingress:" not in policy
    assert f"podSelector:\n    matchLabels:\n      app.kubernetes.io/name: {NAME}\n" in policy
    egress = _egress(policy)
    assert set(egress) == {"DNS", "postgres", "identityProvider", "keyService", "collector"}
    assert policy.count("- to:") == len(egress)
    assert egress["DNS"] == ([], [53, 53]) and policy.count("k8s-app: kube-dns") == 1
    assert egress["postgres"][1] == [5432] and egress["collector"][1] == [4318]
    assert egress["identityProvider"] == (["10.30.1.7/32"], [8080 if env == "preview" else 443])
    assert egress["keyService"] == (["10.30.1.8/32", "10.30.1.9/32"], [443])
    # It has no port and no Service, so there is nothing to connect to either.
    assert "ports:" not in manifests[("Deployment", NAME)] and ("Service", NAME) not in manifests


@needs_helm
def test_a_destination_without_an_address_is_refused_not_opened() -> None:
    no_collector = rendered("production", *ON, f"--set={DESTINATIONS}.collector.cidrs=null")
    assert "collector" not in _egress(no_collector[("NetworkPolicy", NAME)])

    unset = f"--set={DESTINATIONS}.keyService.cidrs=null"
    sandbox = _egress(rendered("sandbox", *ON, unset)[("NetworkPolicy", NAME)])
    assert set(sandbox) == {"DNS", "postgres", "identityProvider", "collector"}


# --------------------------------------------------------------------------- the migration job


@needs_helm
@pytest.mark.parametrize("env", EVERY)
def test_the_migration_job_has_an_identity_that_exists_before_it(env: str) -> None:
    """It makes the passwords of ClickHouse's two service users. Nothing else of a first release exists yet."""
    manifests = rendered(env)
    account, job = manifests[("ServiceAccount", "horizon-migrations")], manifests[("Job", "horizon-migrations")]

    def hook(text: str) -> tuple[str, int]:
        when = re.search(r"helm.sh/hook: (\S+)", text)
        weight = re.search(r'helm.sh/hook-weight: "(-?\d+)"', text)
        assert when and weight
        return when.group(1), int(weight.group(1))

    assert hook(account)[0] == hook(job)[0] == "pre-install,pre-upgrade"
    assert hook(account)[1] < hook(job)[1]
    assert "helm.sh/hook-delete-policy: before-hook-creation\n" in account  # it stays for the Job, and for the next one
    assert "automountServiceAccountToken: false" in account and "automountServiceAccountToken: false" in job
    users = {name for (kind, name), text in manifests.items() if "serviceAccountName: horizon-migrations\n" in text}
    assert users == {"horizon-migrations"}
