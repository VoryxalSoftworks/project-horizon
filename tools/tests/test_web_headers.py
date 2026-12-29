"""Every answer of the web app, and of the admin console's, carries the security headers (issues #382 and #571,
08-multi-tenancy-and-security §7).

nginx drops a server's `add_header` lines in a location that has one of its own, so each location is asked. The
server is each image's nginx with the files its Dockerfile copies, and with the files its chart mounts over them. Standard library and pytest only. Skips where helm or a Docker engine that runs Linux images is missing (the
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
CONSOLE_DOCKERFILE = (ROOT / "infra/docker/console-web.Dockerfile").read_text(encoding="utf-8")
CONSOLE_NGINX = (ROOT / "infra/docker/console-web/nginx.conf").read_text(encoding="utf-8")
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
CONSOLE_REQUESTS = {
    "= /healthz": [("/healthz", 200)],
    "= /readyz": [("/readyz", 200)],
    "= /livez": [("/livez", 200)],
    "/console/": [("/console/v1/tenants?slug=a", 200)],
    "/assets/": [("/assets/app.js", 200), ("/assets/missing.js", 404)],
    "= /config.json": [("/config.json", 200)],
    "= /version.json": [("/version.json", 200)],
    "/": [("/", 200), ("/tenants", 200)],
}
# In the place of the console's service: answers any request with an ETag, a body worth compressing and what it was sent.
# Two steps, because nginx itself would judge an If-Match on an answer of its own.
SERVICE = """
server {
    listen 127.0.0.1:8000;
    access_log off;
    location / {
        add_header X-Seen "$request_uri $http_if_match $http_authorization";
        proxy_set_header If-Match "";
        proxy_pass http://127.0.0.1:8001;
    }
}
server {
    listen 127.0.0.1:8001;
    access_log off;
    location / {
        default_type application/json;
        add_header ETag '"v1"';
        return 200 '["%s"]';
    }
}
""" % ("a" * 4000)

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

Ask = Callable[..., tuple[int, dict[str, list[str]]]]


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout.strip()


def _serve(folder: Path, extra: dict[str, str], dockerfile: str = DOCKERFILE) -> Iterator[Ask]:
    """The image's nginx, with `extra` (path in the container → text) over the files the Dockerfile copies."""
    image = re.findall(r"^FROM (nginx\S+)", dockerfile, re.MULTILINE)[-1]
    files = {
        f"{WEB_ROOT}/index.html": "<div id=root></div>",
        f"{WEB_ROOT}/assets/app.js": "",
        f"{WEB_ROOT}/version.json": "{}",
        f"{WEB_ROOT}/openapi.yaml": "openapi: 3.1.0",
    }
    for source, target in re.findall(r"^COPY (infra/\S+) (\S+)$", dockerfile, re.MULTILINE):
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

        def ask(url: str, *headers_sent: str) -> tuple[int, dict[str, list[str]]]:
            command = ("exec", container, "curl", "-s", "--path-as-is", "--retry", "20", "--retry-connrefused", "--retry-delay", "1")
            sent = [part for header in headers_sent for part in ("-H", header)]
            head, _, _ = _docker(*command, *sent, "-D", "-", "-o", "/dev/null", f"http://127.0.0.1:8080{url}").replace("\r", "").partition("\n\n")
            status, *lines = head.splitlines()
            headers: dict[str, list[str]] = {}
            for line in lines:
                name, _, value = line.partition(": ")
                headers.setdefault(name.lower(), []).append(value)
            return int(status.split()[1]), headers

        ask.log = lambda: _docker("logs", container)  # type: ignore[attr-defined]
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


@pytest.fixture(scope="module")
def console(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Ask]:
    """The admin console's image with what the chart mounts, and a stand-in for the service beside it."""
    manifests = rendered(
        "dev",
        "--set=console.enabled=true",
        f"--set=console.signIn.issuer={PROVIDER}/realms/horizon-platform",
        "--set=console.network.destinations.identityProvider.cidrs={10.10.1.7/32}",
    )
    files = mounted_files(manifests, "horizon-console") | {"/etc/nginx/conf.d/service.conf": SERVICE}
    yield from _serve(tmp_path_factory.mktemp("console"), files, CONSOLE_DOCKERFILE)


def _policy(headers: dict[str, list[str]]) -> dict[str, list[str]]:
    values = headers.get("content-security-policy", [])
    assert len(values) == 1, f"one Content-Security-Policy, not {len(values)}"
    directives = [part.split() for part in values[0].split(";") if part.strip()]
    return {name: sources for name, *sources in directives}


@pytest.mark.parametrize(("requests", "source"), ((REQUESTS, NGINX), (CONSOLE_REQUESTS, CONSOLE_NGINX)))
def test_every_location_of_nginx_is_requested(requests: dict[str, object], source: str) -> None:
    assert set(requests) == set(re.findall(r"^\s*location (.+?) \{", source, re.MULTILINE))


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


@needs_nginx
@pytest.mark.parametrize(("url", "status"), [request for group in CONSOLE_REQUESTS.values() for request in group])
def test_the_admin_console_answers_with_the_same_headers_and_no_object_store(
    console: Ask, url: str, status: int
) -> None:
    answered, headers = console(url)
    policy = _policy(headers)

    assert answered == status
    assert policy == {
        "default-src": ["'self'"],
        "script-src": ["'self'"],
        "connect-src": ["'self'", PROVIDER],
        "form-action": ["'self'", PROVIDER],
        "frame-ancestors": ["'none'"],
        "base-uri": ["'none'"],
        "object-src": ["'none'"],
    }
    assert headers["x-content-type-options"] == ["nosniff"]
    assert headers["referrer-policy"] == ["strict-origin-when-cross-origin"]


@needs_nginx
def test_an_etag_and_an_if_match_pass_the_consoles_door_unchanged(console: Ask) -> None:
    """A weak ETag (`W/"v1"`), which compression makes, matches no If-Match: every change would be refused."""
    sent = ('If-Match: "v1"', "Authorization: Bearer synthetic", "Accept-Encoding: gzip, br", "Accept: application/json")
    status, headers = console("/console/v1/tenants/1?slug=a%20b", *sent)

    assert status == 200 and headers["etag"] == ['"v1"']
    assert "content-encoding" not in headers
    assert headers["x-seen"] == ['/console/v1/tenants/1?slug=a%20b "v1" Bearer synthetic']


@needs_nginx
def test_the_console_reaches_its_service_under_its_own_path_only(console: Ask) -> None:
    for url in ("/", "/tenants", "/openapi.json", "/console", "/console/%2e%2e/metrics", "/console/../metrics"):
        assert "x-seen" not in console(url)[1], url
    # A disguised path keeps its disguise, so it is no route of the service.
    assert console("/assets/%2e%2e/console/v1/tenants")[1]["x-seen"][0].strip() == "/assets/%2e%2e/console/v1/tenants"


@needs_nginx
def test_the_consoles_access_log_has_no_query_and_no_referer(console: Ask) -> None:
    console("/callback?code=a-sign-in-code", "Referer: http://localhost:5174/tenants?slug=a-customer")
    console("/console/v1/tenants?slug=a-customer")

    log = console.log()  # type: ignore[attr-defined]
    assert '"GET /console/v1/tenants" 200' in log
    assert "a-sign-in-code" not in log and "a-customer" not in log
