"""Local stack in Docker Compose (issue #70), the CI integration job that mirrors it (issue #76), and the
local telemetry backend (issue #74).

Each test pins one acceptance criterion. The compose file is read through `docker compose config`, so
these tests need Docker (CI runners have it) but nothing beyond the standard library and pytest.
`test_stack_starts_healthy` and `test_lgtm_receives_otlp` start real containers; they run only with
HORIZON_STACK_TEST=1.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.request
from base64 import b64encode
from functools import cache
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = "infra/docker/compose.yaml"
DOCS = "docs/03-engineering/development-workflow.md"
SERVICES = {"postgres", "clickhouse", "valkey", "minio", "temporal", "keycloak", "mailpit", "lgtm"}
MEMORY_BUDGET_GIB = 6  # leaves a 16 GB laptop room for the OS, an IDE, a browser and the API
TEMPORAL_SERVER_LABEL = "horizon.temporal-server"  # server version the Temporal CLI embeds
VERSION_LABEL = "horizon.version"  # required when a registry only offers a floating tag

needs_docker = pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not installed")
needs_containers = pytest.mark.skipif(
    os.environ.get("HORIZON_STACK_TEST") != "1" or shutil.which("docker") is None,
    reason="starts real containers: set HORIZON_STACK_TEST=1 with Docker installed",
)


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


@cache
def compose() -> dict[str, Any]:
    proc = subprocess.run(
        ["docker", "compose", "-f", COMPOSE, "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def services() -> dict[str, dict[str, Any]]:
    return compose()["services"]


def split_image(ref: str) -> tuple[str, str, str]:
    """`repo:tag@sha256:…` → (repo, tag, digest)."""
    name, _, digest = ref.partition("@")
    repo, _, tag = name.rpartition(":") if ":" in name.split("/")[-1] else (name, "", "")
    return repo, tag, digest


# -- Criterion 1: every service (lgtm since #74), each with a health check --------------------------------------


@needs_docker
def test_compose_services_have_healthchecks() -> None:
    svc = services()
    assert set(svc) == SERVICES  # no one-shot jobs: `up --wait` fails once a container exits
    assert compose()["name"] == "horizon"
    for name in SERVICES:
        check = svc[name].get("healthcheck", {})
        assert check.get("test") and not check.get("disable"), f"{name} has no health check"


def test_check_py_validates_compose() -> None:
    sys.path.insert(0, str(ROOT / "tools"))
    import check

    cmds = [cmd for name, cmd, _, _ in check.CHECKS["infra"] if name == "compose-config"]
    assert cmds == [["docker", "compose", "-f", COMPOSE, "config", "-q"]]


@needs_docker
def test_ports_bind_to_localhost_only() -> None:
    for name, spec in services().items():
        for port in spec.get("ports", []):
            assert port.get("host_ip") == "127.0.0.1", f"{name} publishes {port} beyond localhost"


@needs_docker
def test_postgres_is_16_and_hosts_keycloak() -> None:
    svc = services()
    _, tag, _ = split_image(svc["postgres"]["image"])
    assert tag.split(".")[0] == "16"
    init = ROOT / "infra/docker/postgres/init"
    assert "create database keycloak" in " ".join(p.read_text(encoding="utf-8").lower() for p in init.glob("*.sql"))
    assert "postgres:5432/keycloak" in svc["keycloak"]["environment"]["KC_DB_URL"]


# -- Criterion 2: versions pinned and equal to sandbox -----------------------------------------------


@needs_docker
def test_images_pinned_by_tag_and_digest() -> None:
    for name, spec in services().items():
        repo, tag, digest = split_image(spec["image"])
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", digest), f"{name}: pin the multi-arch digest"
        assert tag, f"{name}: name a tag next to the digest"
        if tag.startswith("latest"):
            assert spec.get("labels", {}).get(VERSION_LABEL), f"{name}: floating tag needs a {VERSION_LABEL} label"


IMAGE_REF = r"^\s*-?\s*(?:image|imageName):\s*[\"']?([\w./-]+):([\w.-]+)(?:@(sha256:[0-9a-f]{64}))?"


def deployed_image_refs() -> list[tuple[str, str, str, str]]:
    """(file, repo, tag, digest) for every image reference in sandbox values and CI workflows; digest may be ""."""
    refs: list[tuple[str, str, str, str]] = []
    files = sorted((ROOT / "infra/environments/sandbox").rglob("*.y*ml")) + sorted(
        (ROOT / ".github/workflows").glob("*.yml")
    )
    for path in files:
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(ROOT))
        for m in re.finditer(IMAGE_REF, text, re.M):
            refs.append((rel, m.group(1), m.group(2), m.group(3) or ""))
        for m in re.finditer(r"repository:\s*[\"']?([\w./-]+)[\"']?\s*\n\s*tag:\s*[\"']?([\w.-]+)", text):
            refs.append((rel, m.group(1), m.group(2), ""))
    return refs


def version(tag: str) -> str:
    """Leading version of a tag: `16.16-bookworm` → `16.16`, `v1.34.1` → `1.34.1`."""
    m = re.match(r"v?(\d+(?:\.\d+)*)", tag)
    return m.group(1) if m else tag


def local_versions() -> dict[str, str]:
    """Image repository (last path segment) → version used locally."""
    out: dict[str, str] = {}
    for spec in services().values():
        repo, tag, _ = split_image(spec["image"])
        labels = spec.get("labels", {})
        out[repo.rsplit("/", 1)[-1]] = labels.get(VERSION_LABEL) or version(tag)
        if TEMPORAL_SERVER_LABEL in labels:
            out["server"] = labels[TEMPORAL_SERVER_LABEL]  # temporalio/server, as the Helm chart runs it
    out["postgresql"] = out["postgres"]  # CloudNativePG operand image
    return out


def local_refs() -> dict[str, tuple[str, str]]:
    """Full image repository → (tag, digest) used locally."""
    out: dict[str, tuple[str, str]] = {}
    for spec in services().values():
        repo, tag, digest = split_image(spec["image"])
        out[repo] = (tag, digest)
    return out


@needs_docker
def test_versions_match_sandbox_and_ci() -> None:
    local, pinned = local_versions(), local_refs()
    assert local["server"], "record the Temporal server version the dev server embeds"
    for path, repo, tag, digest in deployed_image_refs():
        if digest and repo in pinned:
            # The same image as compose: tag and digest must both match (a floating tag has no version to compare).
            assert (tag, digest) == pinned[repo], f"{path}: {repo}:{tag}@{digest} differs from {COMPOSE}"
            continue
        key = repo.rsplit("/", 1)[-1]
        if key in local:
            assert version(tag) == local[key], f"{path}: {repo}:{tag} differs from {COMPOSE} ({local[key]})"


def test_version_matcher_catches_drift(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sandbox = tmp_path / "infra/environments/sandbox"
    sandbox.mkdir(parents=True)
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (sandbox / "cnpg.values.yaml").write_text("imageName: ghcr.io/cloudnative-pg/postgresql:16.9-bookworm\n")
    (sandbox / "valkey.values.yaml").write_text("image:\n  repository: valkey/valkey\n  tag: 9.2.2-alpine\n")
    digest = "sha256:" + "ab" * 32
    (tmp_path / ".github/workflows/ci.yml").write_text(
        f"    services:\n      minio:\n        image: cgr.dev/chainguard/minio:latest-dev@{digest}\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    refs = {(repo, version(tag), d) for _, repo, tag, d in deployed_image_refs()}
    assert refs == {
        ("ghcr.io/cloudnative-pg/postgresql", "16.9", ""),
        ("valkey/valkey", "9.2.2", ""),
        ("cgr.dev/chainguard/minio", "latest-dev", digest),
    }


# -- Criterion 3: make up, down and reset -------------------------------------------------------------


def recipe(target: str) -> str:
    m = re.search(rf"^{target}:.*\n((?:\t.*\n)+)", read("Makefile"), re.M)
    assert m, f"no recipe for {target}"
    return m.group(1)


def test_make_stack_recipes() -> None:
    assert re.search(r"^\.PHONY:.*\breset\b", read("Makefile"), re.M)
    assert "up -d --wait" in recipe("up")
    assert re.search(r"\bdown\b(?!.*-v)", recipe("down"))
    assert re.search(r"\bdown\b.*(-v|--volumes)", recipe("reset"))
    for target in ("up", "down", "reset"):
        body = recipe(target)
        assert "$(error" not in body and "COMPOSE" in body, target
    assert re.search(rf"^COMPOSE\s*:?=\s*docker compose -f {re.escape(COMPOSE)}\s*$", read("Makefile"), re.M)


@pytest.mark.skipif(shutil.which("make") is None, reason="make not installed")
@needs_containers
def test_stack_starts_healthy() -> None:
    try:
        up = subprocess.run(["make", "up"], cwd=ROOT, capture_output=True, text=True, timeout=600)
        assert up.returncode == 0, up.stdout + up.stderr
        ps = subprocess.run(
            ["docker", "compose", "-f", COMPOSE, "ps", "--format", "json"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout
        rows = [json.loads(line) for line in ps.splitlines() if line.strip()]
        health = {r["Service"]: r["Health"] for r in rows}
        assert health == dict.fromkeys(SERVICES, "healthy"), health
        down = subprocess.run(["make", "down"], cwd=ROOT, capture_output=True, text=True, timeout=300)
        assert down.returncode == 0, down.stderr
    finally:
        subprocess.run(["make", "reset"], cwd=ROOT, capture_output=True, text=True, timeout=300)


# -- Criterion 4: memory documented and within a 16 GB laptop ---------------------------------------


@needs_docker
def test_memory_budget_documented() -> None:
    svc = services()
    limits = {name: int(spec.get("mem_limit", 0)) for name, spec in svc.items()}
    assert all(limits.values()), f"every service needs a mem_limit: {limits}"
    assert sum(limits.values()) <= MEMORY_BUDGET_GIB * 2**30, limits
    section = re.search(r"### Local stack\n(.*?)(?=\n## |\n### |\Z)", read(DOCS), re.S)
    assert section, f"{DOCS} has no Local stack section"
    table = section.group(1)
    for name in SERVICES:
        assert re.search(rf"^\| `{name}` \|", table, re.M), f"{name} missing from the memory table"
    assert re.search(r"^\| \*\*Total\*\* \|", table, re.M) and "16 GB" in table


# -- Issue #76: the CI integration job runs the same services and tests as `make up` -----------------

CI = ".github/workflows/ci.yml"
INTEGRATION_JOB = "integration"
INTEGRATION_SERVICES = {"postgres", "clickhouse", "valkey", "minio", "temporal", "keycloak", "mailpit"}
# The one allowed difference: CI's Keycloak keeps its embedded dev database, since PostgreSQL has no `keycloak`
# database before the job's steps run (ci.yml explains it).
CI_ONLY_UNSET = {"keycloak": {"KC_DB", "KC_DB_URL", "KC_DB_USERNAME", "KC_DB_PASSWORD"}}
COVERAGE_MARKER = "<!-- horizon:coverage -->"


def block(text: str, key: str, indent: int, required: bool = True) -> str:
    """Lines under the YAML key `key:` written at `indent` spaces: every following line indented deeper."""
    pad = " " * indent
    m = re.search(rf"^{pad}{re.escape(key)}:[^\n]*\n((?:(?:{pad} [^\n]*)?\n)*)", text, re.M)
    assert m or not required, f"no `{key}:` at indent {indent}"
    return m.group(1) if m else ""


def scalar(text: str, key: str, indent: int) -> str | None:
    m = re.search(rf"^{' ' * indent}{re.escape(key)}:[ \t]*(.+?)(?:[ \t]+#.*)?$", text, re.M)
    return m.group(1).strip("\"'") if m else None


def ci_job(name: str = INTEGRATION_JOB) -> str:
    return block(block(read(CI), "jobs", 0), name, 2)


def ci_services() -> dict[str, str]:
    text = block(ci_job(), "services", 4)
    return {name: block(text, name, 6) for name in re.findall(r"^ {6}([\w-]+):\s*$", text, re.M)}


@needs_docker
def test_ci_integration_services_match_compose() -> None:
    ci, local = ci_services(), services()
    assert set(ci) == INTEGRATION_SERVICES
    for name, text in ci.items():
        spec = local[name]
        assert scalar(text, "image", 8) == spec["image"], f"{name}: image differs from {COMPOSE}"
        ports = re.search(r"^ {8}ports:\s*\[(.*)\]", text, re.M)
        assert ports, f"{name}: list the ports inline"
        assert {p.strip().strip("\"'") for p in ports.group(1).split(",")} == {
            f"{p['published']}:{p['target']}" for p in spec["ports"]
        }, f"{name}: host ports differ from {COMPOSE}, so the local defaults would not reach it"
        env = re.findall(r"^ {10}(\w+):[ \t]*(.*?)[ \t]*$", block(text, "env", 8, required=False), re.M)
        expected_env = {k: v for k, v in spec.get("environment", {}).items() if k not in CI_ONLY_UNSET.get(name, set())}
        assert {k: v.strip("\"'") for k, v in env} == expected_env, f"{name}: env differs"
        command = scalar(text, "command", 8)
        assert (shlex.split(command) if command else None) == spec.get("command"), f"{name}: command differs"
        options = block(text, "options", 8)
        assert "--health-cmd" in options, f"{name}: the job must wait until the service is healthy"
        for limit, value in spec.get("ulimits", {}).items():
            assert f"--ulimit {limit}={value['soft']}:{value['hard']}" in options, f"{name}: ulimit {limit}"


def test_ci_integration_runs_the_local_command() -> None:
    job = ci_job()
    assert scalar(job, "working-directory", 8) == "backend"
    assert "uv run --no-sync pytest -m integration " in job, "the integration tests, and not the unit tests again (#338)"
    # An assignment (`HORIZON_X: …` in env, `HORIZON_X=…` in a run line) is an override; reading the
    # `vars.HORIZON_*` repository variables in runs-on, or comparing one with `==` (issues #199 and #331), is not.
    assert not re.search(r"HORIZON_\w+\s*(?::|=(?!=))", job), "no HORIZON_* override: CI uses the same local defaults as `make up`"


def test_a_part_has_room_over_its_usual_time() -> None:
    """The limit is there for a hang. At 10 minutes it cut off parts that were only on a slow runner (issue #560)."""
    times = json.loads(read("backend/tests/integration_times.json"))
    parts = int(re.search(r"--part \$\{\{ matrix\.part \}\}/(\d+)", ci_job())[1])
    limit = int((scalar(ci_job(), "timeout-minutes", 4) or "0").split()[0]) * 60
    assert max(times.values()) < sum(times.values()) / parts / 3, "one file alone would decide how long its part takes"
    # A slow runner takes nearly twice the middle time, and the services and the setup take two minutes.
    assert limit >= 2 * (max(times.values()) + 120)


def test_ci_integration_reports_coverage() -> None:
    job = ci_job()
    assert re.search(r"pytest -m .* --cov\b", job), "the test run collects coverage"
    parts = re.search(r"^ {8}part: \[([\d, ]+)\]", job, re.M)
    total = re.search(r"--part \$\{\{ matrix\.part \}\}/(\d+)", job)
    assert parts and total, "the suite runs in parts"
    assert parts.group(1) == ", ".join(str(n) for n in range(1, int(total.group(1)) + 1)), "every part runs"

    # The unit tests run once, in `backend`, and their data joins the report (#338).
    assert re.search(r"uv run pytest .*--cov --cov-report=(?:\s|$)", ci_job("backend"))
    assert "COVERAGE_FILE: .coverage.unit" in ci_job("backend")
    assert len(re.findall(r"uv run (?:--no-sync )?pytest\b", read(CI))) == 2, "no other job runs the backend tests"
    assert tomllib.loads(read("backend/pyproject.toml"))["tool"]["coverage"]["run"]["relative_files"] is True

    job = ci_job("coverage")
    assert "needs: [changes, backend, integration]" in job
    assert f"for part in unit {parts.group(1).replace(',', '')}; do" in job, "a missing part is named in the report"
    locked = next(p for p in tomllib.loads(read("backend/uv.lock"))["package"] if p["name"] == "coverage")["version"]
    assert set(re.findall(r"uvx coverage@([\d.]+)", job)) == {locked}, "the version that wrote the data reads it"
    assert re.search(r"coverage@[\d.]+ combine", job)
    assert re.search(r"coverage@[\d.]+ report --format=markdown", job)
    assert "$GITHUB_STEP_SUMMARY" in job and COVERAGE_MARKER in job
    assert scalar(block(job, "permissions", 4), "pull-requests", 6) == "write"
    groups = tomllib.loads(read("backend/pyproject.toml"))["dependency-groups"]["dev"]
    assert any(isinstance(dep, str) and dep.startswith("pytest-cov") for dep in groups)


# -- Issue #74: the local telemetry backend -----------------------------------------------------------

GRAFANA_URL = "http://localhost:3000"  # as documented; the test uses 127.0.0.1 (see the backend settings)
OTLP_HTTP = "http://127.0.0.1:4318"
GRAFANA_LOGIN = "admin:admin"


@needs_docker
def test_telemetry_url_documented() -> None:
    lgtm = services()["lgtm"]
    published = {(p["published"], p["target"]) for p in lgtm["ports"]}
    assert published == {("3000", 3000), ("4317", 4317), ("4318", 4318)}
    section = re.search(r"### Local stack\n(.*?)(?=\n## |\n### |\Z)", read(DOCS), re.S)
    assert section, f"{DOCS} has no Local stack section"
    row = re.search(r"^\| `lgtm` \|(.*)$", section.group(1), re.M)
    assert row, "lgtm missing from the Local stack table"
    assert GRAFANA_URL in row.group(1) and "4318" in row.group(1)
    settings = read("backend/src/horizon/core/settings.py")
    assert f'"otlp_endpoint": "{OTLP_HTTP}"' in settings, "the backend's local default must reach lgtm"


def _span_payload(trace_id: str) -> bytes:
    """One span in OTLP/JSON, from a service named like the backend's."""
    now = time.time_ns()
    span = {
        "traceId": trace_id,
        "spanId": os.urandom(8).hex(),
        "name": "stack test",
        "kind": 2,
        "startTimeUnixNano": str(now - 1_000_000),
        "endTimeUnixNano": str(now),
    }
    resource = {"attributes": [{"key": "service.name", "value": {"stringValue": "horizon-stack-test"}}]}
    return json.dumps({"resourceSpans": [{"resource": resource, "scopeSpans": [{"spans": [span]}]}]}).encode()


def _get(url: str) -> tuple[int, bytes]:
    login = b64encode(GRAFANA_LOGIN.encode()).decode()
    request = urllib.request.Request(url, headers={"Authorization": f"Basic {login}"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - fixed loopback URL
            return response.status, response.read()
    except OSError:
        return 0, b""


@needs_containers
def test_lgtm_receives_otlp() -> None:
    """A span posted to the OTLP HTTP port can be read back from Tempo through Grafana."""
    compose_cmd = ["docker", "compose", "-f", COMPOSE]
    was_running = subprocess.run(
        [*compose_cmd, "ps", "-q", "lgtm"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()
    try:
        up = subprocess.run(
            [*compose_cmd, "up", "-d", "--wait", "lgtm"], cwd=ROOT, capture_output=True, text=True, timeout=300
        )
        assert up.returncode == 0, up.stdout + up.stderr
        trace_id = os.urandom(16).hex()
        post = urllib.request.Request(
            f"{OTLP_HTTP}/v1/traces", data=_span_payload(trace_id), headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(post, timeout=5) as response:  # noqa: S310 - fixed loopback URL
            assert response.status == 200
        url = f"{GRAFANA_URL.replace('localhost', '127.0.0.1')}/api/datasources/proxy/uid/tempo/api/traces/{trace_id}"
        deadline = time.monotonic() + 60
        status, body = _get(url)
        while status != 200 and time.monotonic() < deadline:
            time.sleep(2)
            status, body = _get(url)
        assert status == 200, f"trace {trace_id} not found in Tempo through Grafana"
        assert b"horizon-stack-test" in body
    finally:
        if not was_running:
            subprocess.run([*compose_cmd, "rm", "-sf", "lgtm"], cwd=ROOT, capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(shutil.which("make") is None, reason="make not installed")
@pytest.mark.parametrize(
    ("services", "set_up"),
    [
        ("", ["db_roles", "lake_local", "keycloak_local"]),
        ("postgres clickhouse", ["db_roles"]),
        ("minio keycloak", ["lake_local", "keycloak_local"]),
        ("valkey", []),
    ],
)
def test_up_starts_only_the_services_named(services: str, set_up: list[str]) -> None:
    said = subprocess.run(["make", "-n", "up", f"SERVICES={services}"], cwd=ROOT, capture_output=True, text=True,
                          check=True).stdout
    first, *rest = [line for line in said.splitlines() if line.strip()]
    assert first.split("--wait")[1].split() == services.split()
    assert re.findall(r"db_roles|lake_local|keycloak_local", "\n".join(rest)) == set_up
