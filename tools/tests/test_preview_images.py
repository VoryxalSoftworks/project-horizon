"""What the `preview` job does at once (infra/scripts/preview-images.sh, issue #609): a part that fails or hangs fails the
job and shows its log, and no part starts before what it needs. `docker`, `kind`, `pnpm` and the rest are stand-ins.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "infra/scripts/preview-images.sh"
# On Windows `bash` may be WSL's, which sees other paths.
BASH = None if sys.platform == "win32" else shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash (the CI workbot job runs these)")
IMAGES = ("api", "worker", "gateway", "web", "console", "console-web")
LOADED = [role for role in IMAGES if role != "gateway"]
IMPORT = "import horizon.ml.foundation.chronos"

# Writes down its call when it begins, and does what the test asked of a call that has these words.
STAND_IN = """#!/usr/bin/env bash
call="$(basename "$0") $*"
echo "$call" >>"$CALLS"
if [ -n "${SLOW:-}" ] && [[ "$call" == *"$SLOW"* ]]; then sleep 1; fi
if [ -n "${HANGS:-}" ] && [[ "$call" == *"$HANGS"* ]]; then (trap '' TERM; exec sleep 61.5) & wait; fi
if [ -n "${FAILS:-}" ] && [[ "$call" == *"$FAILS"* ]]; then echo "broken on purpose: $FAILS" >&2; exit 1; fi
if [ -n "${FAILS_TOO:-}" ] && [[ "$call" == *"$FAILS_TOO"* ]]; then echo "broken too: $FAILS_TOO" >&2; exit 1; fi
if [[ "$call" == *"docker info"* ]]; then cat "$DRIVER"; fi
if [[ "$call" == *"image inspect"* ]]; then echo 2300000000; fi
if [[ "$call" == *content_type* ]]; then echo -n "200 text/html"
elif [[ "$call" == *api/console* ]]; then echo -n 404
elif [[ "$call" == *http_code* ]]; then echo -n "${ANSWER:-401}"; fi
"""


class Preview:
    def __init__(self, folder: Path) -> None:
        self.calls = folder / "calls"
        self.driver = folder / "driver"
        self.driver.write_text("overlayfs\n")
        self.summary = folder / "summary"
        self.root = folder / "repo"
        scripts = self.root / "infra/scripts"
        scripts.mkdir(parents=True)
        shutil.copy(SCRIPT, scripts)
        for name in ("preview-workflow.sh", "console-images.sh"):
            (scripts / name).write_text(STAND_IN, newline="\n")
        tools = folder / "bin"
        tools.mkdir()
        for name in ("docker", "kind", "pnpm", "curl"):
            (tools / name).write_text(STAND_IN, newline="\n")
            (tools / name).chmod(0o755)
        self.tools = tools
        self.env = {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(folder), "CALLS": str(self.calls),
            "DRIVER": str(self.driver), "GITHUB_STEP_SUMMARY": str(self.summary),
        }

    def run(self, *command: str, **env: str) -> tuple[int, str]:
        assert BASH
        done = subprocess.run(
            [BASH, "infra/scripts/preview-images.sh", *command],
            cwd=self.root, env=self.env | env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=50,
        )
        return done.returncode, done.stdout

    def called(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []


@pytest.fixture
def preview(tmp_path: Path) -> Preview:
    return Preview(tmp_path)


def test_everything_is_built_checked_and_loaded(preview: Preview) -> None:
    code, said = preview.run("prepare", "abc123")

    assert code == 0, said
    called = preview.called()
    for role in IMAGES:
        [build] = [call for call in called if f"-f infra/docker/{role}.Dockerfile" in call]
        assert "HORIZON_COMMIT=abc123" in build and f"-t horizon-{role}:ci" in build
    loads = [call for call in called if call.startswith("docker save")]
    assert sorted(loads) == sorted(f"docker save horizon-{role}:ci" for role in LOADED)
    imports = [call for call in called if "preview-control-plane ctr --namespace=k8s.io images import" in call]
    assert len(imports) == len(LOADED)
    for command in ("preview-workflow.sh cluster", "preview-workflow.sh services", "console-images.sh "):
        assert command in called
    assert any(IMPORT in call for call in called) and any("/agent/v1/heartbeat" in call for call in called)


@pytest.mark.parametrize(
    ("words", "part"),
    [
        *((f"infra/docker/{role}.Dockerfile", f"image-{role}") for role in IMAGES),
        ("preview-workflow.sh cluster", "cluster"),
        ("preview-workflow.sh services", "services"),
        ("pnpm install", "browser"),
        ("playwright install", "browser"),
        *((f"docker save horizon-{role}:ci", "load") for role in LOADED),
        ("images import", "load"),
        ("--name gateway", "check-gateway"),
        (IMPORT, "check-worker"),
        ("console-images.sh", "check-console"),
    ],
)
def test_a_check_that_fails_fails_the_step_and_shows_its_log(preview: Preview, words: str, part: str) -> None:
    code, said = preview.run("prepare", "abc123", FAILS=words)

    assert code == 1
    assert f"::error::{part} failed" in said and f"broken on purpose: {words}" in said


def test_a_gateway_that_lets_a_request_in_fails_the_step(preview: Preview) -> None:
    code, said = preview.run("prepare", "abc123", ANSWER="200")

    assert code == 1
    assert "::error::check-gateway failed" in said and "answered 200 without a certificate, not 401" in said


@pytest.mark.parametrize("words", ["infra/docker/worker.Dockerfile", "preview-workflow.sh cluster", IMPORT])
def test_a_part_that_hangs_ends_at_the_limit(preview: Preview, words: str) -> None:
    begun = time.monotonic()
    code, said = preview.run("prepare", "abc123", HANGS=words, HORIZON_PREVIEW_PART_LIMIT="3")

    assert code == 1 and "stopped: longer than 3 s" in said
    assert time.monotonic() - begun < 25


def test_what_a_stopped_part_started_ends_with_it(preview: Preview) -> None:
    """Also what ignores the first signal: a build or a cluster that goes on would take the runner from the next step."""
    preview.run("prepare", "abc123", HANGS="infra/docker/worker.Dockerfile", HORIZON_PREVIEW_PART_LIMIT="2")
    left = subprocess.run(["ps", "-A", "-o", "args"], capture_output=True, text=True, check=True).stdout

    assert "sleep 61.5" not in left


def test_a_part_that_ends_in_time_leaves_no_clock_behind(preview: Preview) -> None:
    assert preview.run("prepare", "abc123", HORIZON_PREVIEW_PART_LIMIT="58.25")[0] == 0
    left = subprocess.run(["ps", "-A", "-o", "args"], capture_output=True, text=True, check=True).stdout

    assert "sleep 58.25" not in left


def test_the_scripts_use_what_macos_has() -> None:
    for name in ("preview-images.sh", "preview-workflow.sh"):
        text = (SCRIPT.parent / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s*(timeout|mapfile|readarray) |(declare|local) -A", text, re.MULTILINE), name


def test_what_needs_a_failed_part_does_not_run(preview: Preview) -> None:
    code, said = preview.run("prepare", "abc123", FAILS="infra/docker/worker.Dockerfile")

    assert code == 1
    assert not any(IMPORT in call or "docker save horizon-worker:ci" in call for call in preview.called())
    assert "console-images.sh " not in preview.called()
    assert "not run: image-worker failed" in said and "not loaded: image-worker failed" in said


def test_an_image_is_loaded_while_a_slower_one_is_built(preview: Preview) -> None:
    code, said = preview.run("prepare", "abc123", SLOW="infra/docker/worker.Dockerfile")

    assert code == 0, said
    loads = [call for call in preview.called() if call.startswith("docker save")]
    assert "horizon-worker:ci" in loads[-1]


def test_the_images_wait_for_the_cluster(preview: Preview) -> None:
    code, said = preview.run("prepare", "abc123", FAILS="preview-workflow.sh cluster")

    assert code == 1 and "not run: cluster failed" in said
    assert not [call for call in preview.called() if call.startswith("docker save")]


def test_the_summary_has_the_times_and_the_sizes(preview: Preview) -> None:
    assert preview.run("prepare", "abc123")[0] == 0
    code, said = preview.run("summary")

    assert code == 0, said
    summary = preview.summary.read_text()
    assert "| image-worker | " in summary and "| worker | 2300 |" in summary


def _hosted(preview: Preview, *, changes: bool) -> None:
    """`sudo` runs nothing here: it says what it would do, and a restart changes the store when it is to work."""
    after = 'echo overlay2 >"$DRIVER"' if changes else ":"
    (preview.tools / "sudo").write_text(
        '#!/usr/bin/env bash\necho "sudo $*" >>"$CALLS"\n'
        f'case "$1" in cat) echo \'{{"mtu": 1400}}\' ;; tee) cat >"$CALLS.json" ;; systemctl) {after} ;; esac\n',
        newline="\n",
    )
    (preview.tools / "sudo").chmod(0o755)


def test_the_classic_store_keeps_the_runners_other_settings(preview: Preview) -> None:
    _hosted(preview, changes=True)
    code, said = preview.run("store", RUNNER_ENVIRONMENT="github-hosted")

    assert code == 0, said
    written = Path(f"{preview.calls}.json").read_text()
    assert '"mtu": 1400' in written and '"containerd-snapshotter": false' in written
    assert "sudo systemctl restart docker" in preview.called()


def test_a_docker_without_the_classic_store_says_what_to_do(preview: Preview) -> None:
    _hosted(preview, changes=False)
    code, said = preview.run("store", RUNNER_ENVIRONMENT="github-hosted")

    assert code == 1 and "remove this step" in said


@pytest.mark.parametrize("runner", ["self-hosted", ""])
def test_the_docker_of_a_pc_is_never_restarted(preview: Preview, runner: str) -> None:
    _hosted(preview, changes=True)

    assert preview.run("store", RUNNER_ENVIRONMENT=runner)[0] == 1
    assert not preview.called()


def test_a_runner_that_has_the_classic_store_is_left_alone(preview: Preview) -> None:
    _hosted(preview, changes=True)
    preview.driver.write_text("overlay2\n")

    assert preview.run("store", RUNNER_ENVIRONMENT="github-hosted")[0] == 0
    assert not [call for call in preview.called() if call.startswith("sudo")]


@pytest.mark.parametrize(
    ("step", "words", "code"),
    [
        (("check", "horizon", "horizon-api"), "", 0),
        (("check", "horizon", "horizon-api"), "exec deploy/horizon-worker-webhooks", 1),
        (("check", "horizon", "horizon-api"), "queues.py webhook", 1),
        (("check", "horizon", "horizon-api"), "queues.py invitation", 1),
        (("check", "horizon", "horizon-api"), "migrations/workflow.py", 1),
        (("browser", "horizon"), "", 0),
        (("browser", "horizon"), "exec deploy/horizon-console", 1),
        (("browser", "horizon"), "exec deploy/horizon-provisioner", 1),
        (("browser", "horizon"), "exec deploy/horizon-api", 1),
        (("browser", "horizon"), "@horizon/web run e2e", 1),
        (("browser", "horizon"), "@horizon/console run e2e", 1),
        (("browser", "horizon"), "console_tenant.py", 1),
    ],
)
def test_a_check_beside_another_still_fails_its_step(
    preview: Preview, tmp_path: Path, step: tuple[str, ...], words: str, code: int
) -> None:
    """The network's checks run in the background: their failure has to reach the step (preview-workflow.sh)."""
    ended, said = _workflow(preview, tmp_path, *step, FAILS=words)

    assert ended == code, said
    beside = "horizon-worker-webhooks" if step[0] == "check" else "horizon-console"
    assert any(f"exec deploy/{beside}" in call for call in preview.called())
    if words:
        assert f"broken on purpose: {words}" in said


def test_the_webhook_is_there_before_the_run_and_the_members_are_compared_before_the_invitation(
    preview: Preview, tmp_path: Path
) -> None:
    code, said = _workflow(preview, tmp_path, "check", "horizon", "horizon-api", SLOW="queues.py")

    assert code == 0, said
    order = [next(at for at, call in enumerate(preview.called()) if words in call)
             for words in ("queues.py webhook", "members-sync", "migrations/workflow.py")]
    assert order == sorted(order)
    [invited] = [at for at, call in enumerate(preview.called()) if "queues.py invitation" in call]
    assert invited > order[1]


def test_the_browsers_run_at_once_with_settings_of_their_own(preview: Preview, tmp_path: Path) -> None:
    code, said = _workflow(preview, tmp_path, "browser", "horizon", SLOW="@horizon/web run e2e")

    assert code == 0, said
    browsers = [call for call in preview.called() if "run e2e" in call]
    assert sorted(browsers) == [f"pnpm --filter @horizon/{app} run e2e" for app in ("console", "portal", "web")]
    script = (ROOT / "infra/scripts/preview-workflow.sh").read_text(encoding="utf-8")
    for other in ('beside console "$ns"', "beside portal\n"):
        assert script.index(other) < script.index('source "$work/account.env"')


@pytest.mark.parametrize(
    ("step", "words", "beside"),
    [
        (("check", "horizon", "horizon-api"), "queues.py webhook", "exec deploy/horizon-worker-webhooks"),
        (("check", "horizon", "horizon-api"), "migrations/workflow.py", "queues.py invitation"),
        (("browser", "horizon"), "@horizon/web run e2e", "@horizon/console run e2e"),
        (("browser", "horizon"), "@horizon/web run e2e", "@horizon/portal run e2e"),
        (("browser", "horizon"), "@horizon/web run e2e", "exec deploy/horizon-provisioner"),
    ],
)
def test_two_checks_that_fail_at_once_are_both_shown(
    preview: Preview, tmp_path: Path, step: tuple[str, ...], words: str, beside: str
) -> None:
    code, said = _workflow(preview, tmp_path, *step, FAILS=words, FAILS_TOO=beside)

    assert code == 1
    assert f"broken on purpose: {words}" in said and f"broken too: {beside}" in said


def _workflow(preview: Preview, tmp_path: Path, *step: str, **env: str) -> tuple[int, str]:
    shutil.copy(ROOT / "infra/scripts/preview-workflow.sh", preview.root / "infra/scripts")
    (preview.root / "backend/tests/core/http").mkdir(parents=True)
    work = tmp_path / "horizon-preview"
    work.mkdir()
    for name in ("tenant", "token", "admin-token", "account.env"):
        (work / name).touch()
    for name in ("kubectl", "uv"):
        shutil.copy(preview.tools / "docker", preview.tools / name)

    done = subprocess.run(
        [str(BASH), "infra/scripts/preview-workflow.sh", *step], cwd=preview.root, env=preview.env | env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30,
    )
    return done.returncode, done.stdout
