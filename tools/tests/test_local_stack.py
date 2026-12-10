"""Local stack in Docker Compose (issue #70).

Each test pins one acceptance criterion. The compose file is read through `docker compose config`, so
these tests need Docker (CI runners have it) but nothing beyond the standard library and pytest.
`test_stack_starts_healthy` starts the real stack; it runs only with HORIZON_STACK_TEST=1.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = "infra/docker/compose.yaml"
DOCS = "docs/03-engineering/development-workflow.md"
SERVICES = {"postgres", "clickhouse", "valkey", "minio", "temporal", "keycloak", "mailpit"}
MEMORY_BUDGET_GIB = 6  # leaves a 16 GB laptop room for the OS, an IDE, a browser and the API
TEMPORAL_SERVER_LABEL = "horizon.temporal-server"  # server version the Temporal CLI embeds
VERSION_LABEL = "horizon.version"  # required when a registry only offers a floating tag

needs_docker = pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not installed")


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


# -- Criterion 1: the seven services, each with a health check --------------------------------------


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


def deployed_image_refs() -> list[tuple[str, str, str]]:
    """(file, repo, tag) for every image reference in sandbox values and CI workflows."""
    refs: list[tuple[str, str, str]] = []
    files = sorted((ROOT / "infra/environments/sandbox").rglob("*.y*ml")) + sorted(
        (ROOT / ".github/workflows").glob("*.yml")
    )
    for path in files:
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"^\s*-?\s*(?:image|imageName):\s*[\"']?([\w./-]+):([\w.-]+)", text, re.M):
            refs.append((str(path.relative_to(ROOT)), m.group(1), m.group(2)))
        for m in re.finditer(r"repository:\s*[\"']?([\w./-]+)[\"']?\s*\n\s*tag:\s*[\"']?([\w.-]+)", text):
            refs.append((str(path.relative_to(ROOT)), m.group(1), m.group(2)))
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


@needs_docker
def test_versions_match_sandbox_and_ci() -> None:
    local = local_versions()
    assert local["server"], "record the Temporal server version the dev server embeds"
    for path, repo, tag in deployed_image_refs():
        key = repo.rsplit("/", 1)[-1]
        if key in local:
            assert version(tag) == local[key], f"{path}: {repo}:{tag} differs from {COMPOSE} ({local[key]})"


def test_version_matcher_catches_drift(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sandbox = tmp_path / "infra/environments/sandbox"
    sandbox.mkdir(parents=True)
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (sandbox / "cnpg.values.yaml").write_text("imageName: ghcr.io/cloudnative-pg/postgresql:16.9-bookworm\n")
    (sandbox / "valkey.values.yaml").write_text("image:\n  repository: valkey/valkey\n  tag: 9.2.2-alpine\n")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    refs = {(repo, version(tag)) for _, repo, tag in deployed_image_refs()}
    assert refs == {("ghcr.io/cloudnative-pg/postgresql", "16.9"), ("valkey/valkey", "9.2.2")}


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


@pytest.mark.skipif(
    os.environ.get("HORIZON_STACK_TEST") != "1" or not (shutil.which("docker") and shutil.which("make")),
    reason="starts the real stack: set HORIZON_STACK_TEST=1 with Docker and make installed",
)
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
