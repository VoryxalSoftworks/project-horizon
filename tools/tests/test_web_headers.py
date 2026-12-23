"""Every answer of the web app carries its security headers (issue #382, 08-multi-tenancy-and-security §7).

nginx drops a server's `add_header` lines in a location that has one of its own, so each location is asked. The
server is the image's nginx with the files the Dockerfile copies, and with the file the `web` chart mounts over
them. Standard library and pytest only. Skips where helm or a Docker engine that runs Linux images is missing (the
Windows runner's runs Windows ones), unless HORIZON_REQUIRE_HELM is set (the CI infra job sets it).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from test_helm_values import mounted_files, rendered

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "infra/docker/web.Dockerfile").read_text(encoding="utf-8")
NGINX = (ROOT / "infra/docker/web/nginx.conf").read_text(encoding="utf-8")
WEB_ROOT = "/usr/share/nginx/html"
PROVIDER = "https://id.example.com"
STORE = "https://lake.example.com:9443"

# One request per location of nginx.conf, with the status it answers. A new location needs a line here.
REQUESTS = {
    "= /healthz": [("/healthz", 200)],
    "/assets/": [("/assets/app.js", 200), ("/assets/missing.js", 404)],
    "= /config.json": [("/config.json", 200)],
    "= /version.json": [("/version.json", 200)],
    "= /openapi.yaml": [("/openapi.yaml", 200)],
    "/": [("/", 200), ("/forecast-runs/1", 200)],
}



def _runs_linux_images() -> bool:
    """Whether a Docker engine answers and runs Linux images. The command alone proves neither."""
    if shutil.which("docker") is None:
        return False
    try:
        info = subprocess.run(
            ["docker", "info", "--format", "{{.OSType}}"], capture_output=True, text=True, check=False, timeout=20
        )
    except subprocess.TimeoutExpired:
        return False
    return info.returncode == 0 and info.stdout.strip() == "linux"


MISSING = [
    name
    for name, there in (("docker for Linux images", _runs_linux_images()), ("helm", shutil.which("helm") is not None))
    if not there
]
if MISSING and os.environ.get("HORIZON_REQUIRE_HELM"):
    raise RuntimeError(f"{MISSING} required here (HORIZON_REQUIRE_HELM is set) but not available")
needs_nginx = pytest.mark.skipif(bool(MISSING), reason=f"not available: {MISSING} (the CI infra job runs these)")

Ask = Callable[[str], tuple[int, dict[str, list[str]]]]


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout.strip()


def _serve(folder: Path, extra: dict[str, str]) -> Iterator[Ask]:
    """The image's nginx, with `extra` (path in the container → text) over the files the Dockerfile copies."""
    image = re.findall(r"^FROM (nginx\S+)", DOCKERFILE, re.MULTILINE)[-1]
    files = {
        f"{WEB_ROOT}/index.html": "<div id=root></div>",
        f"{WEB_ROOT}/assets/app.js": "",
        f"{WEB_ROOT}/version.json": "{}",
        f"{WEB_ROOT}/openapi.yaml": "openapi: 3.1.0",
    }
    for source, target in re.findall(r"^COPY (infra/\S+) (\S+)$", DOCKERFILE, re.MULTILINE):
        files[target] = (ROOT / source).read_text(encoding="utf-8")
    files |= extra
    container = _docker("create", image)
    try:
        for number, (target, text) in enumerate(files.items()):
            # A tree of its own for each file: `docker cp` makes no missing parent, but it copies directories.
            tree = folder / str(number)
            path = tree / target.lstrip("/")
            path.parent.mkdir(parents=True)
            path.write_text(text, encoding="utf-8", newline="\n")
            _docker("cp", f"{tree}/.", f"{container}:/")
        _docker("start", container)

        def ask(url: str) -> tuple[int, dict[str, list[str]]]:
            command = ("exec", container, "curl", "-s", "--retry", "20", "--retry-connrefused", "--retry-delay", "1")
            head, _, _ = _docker(*command, "-i", f"http://127.0.0.1:8080{url}").replace("\r", "").partition("\n\n")
            status, *lines = head.splitlines()
            headers: dict[str, list[str]] = {}
            for line in lines:
                name, _, value = line.partition(": ")
                headers.setdefault(name.lower(), []).append(value)
            return int(status.split()[1]), headers

        yield ask
    finally:
        _docker("rm", "-f", container)


@pytest.fixture(scope="module")
def image(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Ask]:
    """The image alone; `/config.json` is the chart's, so here it is a stand-in."""
    yield from _serve(tmp_path_factory.mktemp("image"), {f"{WEB_ROOT}/config.json": "{}"})


@pytest.fixture(scope="module")
def deployed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Ask]:
    """The image with what the chart mounts."""
    values = (f"--set=web.signIn.issuer={PROVIDER}/realms/horizon", f"--set=web.objectStore.origin={STORE}")
    manifests = rendered("dev", *values)
    yield from _serve(tmp_path_factory.mktemp("deployed"), mounted_files(manifests))


def _policy(headers: dict[str, list[str]]) -> dict[str, list[str]]:
    values = headers.get("content-security-policy", [])
    assert len(values) == 1, f"one Content-Security-Policy, not {len(values)}"
    directives = [part.split() for part in values[0].split(";") if part.strip()]
    return {name: sources for name, *sources in directives}


def test_every_location_of_nginx_is_requested() -> None:
    assert set(REQUESTS) == set(re.findall(r"^\s*location (.+?) \{", NGINX, re.MULTILINE))


@needs_nginx
@pytest.mark.parametrize(("url", "status"), [request for group in REQUESTS.values() for request in group])
def test_every_location_answers_with_the_environments_policy(deployed: Ask, url: str, status: int) -> None:
    answered, headers = deployed(url)
    policy = _policy(headers)

    assert answered == status
    assert policy["default-src"] == policy["script-src"] == ["'self'"]  # no inline script, no other origin
    assert policy["connect-src"] == ["'self'", PROVIDER, STORE]
    assert policy["form-action"] == ["'self'", PROVIDER]  # sign-out posts a form to it
    assert policy["frame-ancestors"] == policy["base-uri"] == policy["object-src"] == ["'none'"]
    assert headers["x-content-type-options"] == ["nosniff"]
    assert headers["referrer-policy"] == ["strict-origin-when-cross-origin"]


@needs_nginx
def test_the_image_alone_allows_only_its_own_origin(image: Ask) -> None:
    _, headers = image("/")
    policy = _policy(headers)

    assert policy["connect-src"] == policy["form-action"] == ["'self'"]
