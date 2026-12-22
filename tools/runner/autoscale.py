"""Autoscaler for the self-hosted CI runners (docs/04-operations/self-hosted-runner.md, issues #221 and #331).

It runs on every contributor's PC with that person's `gh` login. Everyone's PC serves the checks of its owner's own
pull requests (label `horizon-ci-<login>`). A repository admin's PC also serves the shared pools, and rescues the
checks of an author whose own PC is not answering.

Every pool is a set of numbered slots. A slot of a Docker pool is two containers: a Docker-in-Docker daemon
(`hz-<label>-<n>-dind`) and a runner joined to its network (`hz-<label>-<n>-runner`), so a job's service
containers answer on `localhost` and two slots never clash on ports. A slot of a light pool is the runner alone.

Every pass the autoscaler counts the queued jobs that ask for each pool's label, starts a just-in-time runner (one
job, then it exits) for each job no idle runner is waiting for, within the pool's maximum and the machine's memory
and load, retires runners idle past a timeout, and stops Docker daemons nobody used for a while. Their volumes stay,
so the image cache stays warm.

Hosted runners come first. While the `HORIZON_RUNNER` variable is unset, every job goes to GitHub's runners
and the pools here only drain jobs already labelled for them, keeping no runner warm. When hosted runners are
unavailable (GitHub refuses to start a job, as it does when the spending limit is reached, or a hosted job sits
queued too long) the autoscaler fails over: it sets `HORIZON_RUNNER` and `HORIZON_RUNNER_LIGHT` to the local
labels and re-runs the jobs that could not start. Switching back to hosted is an operator's decision.

The service updates itself from `main`, and removes its runners and stops once its owner loses write access.

Standard library only. GitHub is reached through the owner's `gh` login and Docker through its CLI; no token is
stored or printed. `decide()` holds the policy and is unit-tested; the rest is plumbing.

    python3 autoscale.py --repo OWNER/REPO [--once] [--dry-run]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import re
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

log = logging.getLogger("autoscale")

IMAGE = "horizon-runner:latest"  # built from infra/runner/Dockerfile by infra/runner/install.sh
DIND_IMAGE = "docker:29-dind"
DOCKER_GID = "123"  # the `docker` group in the runner image: the runner user may use the daemon's socket
WORK = "/home/runner/_work"  # the same path in the runner and its daemon, so `docker run -v $PWD:…` works
SOCKET_DIR = "/var/run/dind"

HOSTED_LABELS = (
    "ubuntu-",
    "windows-",
    "macos-",
)  # runs-on values GitHub's own runners serve
NOT_STARTED = "job was not started"  # GitHub's annotation when it refuses a job (billing, spending limit)
STUCK_AFTER_S = (
    900  # a hosted job queued this long counts as hosted runners being unavailable
)
CHECK_HOSTED_EVERY_S = 120
LOCAL_VARIABLES = {
    "HORIZON_RUNNER": "horizon-wsl",
    "HORIZON_RUNNER_LIGHT": "horizon-wsl-light",
}

CONTRIBUTOR_PREFIX = "horizon-ci-"  # + the login of the pull request's author (.github/workflows/ci.yml)
MAX_DOCKER_JOBS = 2  # on one PC, over all its pools: three saturated a 4-core PC until WSL stopped answering
DOCKER_JOBS_SETTING = "HORIZON_RUNNER_DOCKER_JOBS"  # a slower PC's own limit, in ~/.config/horizon/ci-runner.conf
RESCUE_AFTER_S = 600  # an admin's PC takes a contributor's job queued this long…
ABSENT_S = 120  # …when none of the author's own runners has been online for this long
CHECK_ACCESS_EVERY_S = 600
LOST_ACCESS_CHECKS = 3  # checks in a row that find no write access before the service removes itself
MAINTAIN_EVERY_S = 3600  # self-update, and registrations left by people who are gone
GH_CALL_S = 0.9  # seconds a pass lasts per API call it makes: GitHub allows a login 5,000 calls an hour
HOME = Path.home() / "horizon-runner"  # where infra/runner/install.sh puts this file
SOURCES = ("infra/runner", "tools/runner")  # a commit on `main` that touches these is an update


@dataclass(frozen=True)
class Pool:
    label: str
    max_slots: int
    min_idle: int = (
        0  # runners kept registered and waiting, for jobs that must start at once
    )
    docker: bool = True  # the slot gets its own Docker daemon
    mem_per_job_mb: int = (
        1500  # memory a new job must find available before its runner starts
    )
    idle_timeout_s: int = 300  # an idle runner above min_idle is retired after this
    dind_idle_timeout_s: int = (
        900  # a daemon whose slot has had no runner this long is stopped
    )
    owner: str = ""  # whose PC this is: part of every name, so two PCs never clash on a runner's name
    key: str = ""  # the pool's short name in container names; the label when empty

    @property
    def author(self) -> str:
        """The only pull request author this pool works for; empty for the shared pools."""
        prefixed = self.label.startswith(CONTRIBUTOR_PREFIX)
        return self.label.removeprefix(CONTRIBUTOR_PREFIX) if prefixed else ""


SHARED_POOLS = (
    Pool("horizon-wsl", max_slots=2, key="wsl"),
    Pool("horizon-wsl-light", max_slots=2, min_idle=1, docker=False, mem_per_job_mb=300, key="light"),
)  # fmt: skip


def pools_for(owner: str, admin: bool) -> tuple[Pool, ...]:
    """The pools a PC serves, most important first: its owner's own checks, then the shared pools of an admin."""
    own = Pool(f"{CONTRIBUTOR_PREFIX}{owner}", max_slots=2, owner=owner, key="ci")
    shared = tuple(replace(pool, owner=owner) for pool in SHARED_POOLS) if admin else ()
    return (own, *shared)


RunnerState = Literal["none", "starting", "idle", "busy"]


@dataclass(frozen=True)
class Slot:
    index: int
    runner: RunnerState = "none"
    idle_since: float | None = None  # when the runner was first seen idle
    dind_running: bool = False
    free_since: float | None = None  # when the slot was last seen without a runner


@dataclass(frozen=True)
class Resources:
    mem_available_mb: int
    load1: float
    cpus: int


@dataclass
class Decision:
    start: list[int] = field(default_factory=list)  # slot indexes to start a runner in
    retire: list[int] = field(
        default_factory=list
    )  # idle runners to deregister and remove
    stop_dind: list[int] = field(
        default_factory=list
    )  # daemons to stop (their volumes stay)


def decide(
    pool: Pool,
    queued: int,
    slots: list[Slot],
    resources: Resources,
    now: float,
    room: int | None = None,
) -> Decision:
    """What to do for one pool, given its queued jobs, its slots and the machine's headroom.

    `room` is how many more Docker jobs the PC may run over all its pools; None means no such limit.
    """
    decision = Decision()
    waiting = [s for s in slots if s.runner in ("starting", "idle")]
    active = [s for s in slots if s.runner != "none"]
    free = sorted(
        (s for s in slots if s.runner == "none"),
        key=lambda s: (not s.dind_running, s.index),
    )

    wanted = max(queued - len(waiting), pool.min_idle - len(waiting), 0)
    by_memory = max(resources.mem_available_mb // pool.mem_per_job_mb, 0)
    overloaded = resources.load1 > resources.cpus * 1.25
    allowed = 0 if overloaded else by_memory
    if not active and queued > 0:
        # Never starve: a pool with work and no runner always gets one.
        allowed = max(allowed, 1)
    # Warm runners are cheap and exist to answer at once, so load never holds them back.
    allowed = max(allowed, pool.min_idle - len(waiting))
    if room is not None:
        allowed = min(allowed, max(room, 0))
    for slot in free[: min(wanted, allowed)]:
        decision.start.append(slot.index)

    surplus = len(waiting) - max(queued, pool.min_idle)
    for slot in sorted(waiting, key=lambda s: s.index, reverse=True):
        if surplus <= 0:
            break
        if (
            slot.runner == "idle"
            and slot.idle_since is not None
            and now - slot.idle_since >= pool.idle_timeout_s
        ):
            decision.retire.append(slot.index)
            surplus -= 1

    for slot in free:
        unused = (
            slot.free_since is not None
            and now - slot.free_since >= pool.dind_idle_timeout_s
        )
        if slot.dind_running and unused and slot.index not in decision.start:
            decision.stop_dind.append(slot.index)
    return decision


def docker_job_limit(environment: Mapping[str, str]) -> int:
    """How many Docker jobs this PC runs at once: its own setting, from 1 to MAX_DOCKER_JOBS."""
    setting = environment.get(DOCKER_JOBS_SETTING, "")
    return min(max(int(setting), 1), MAX_DOCKER_JOBS) if setting.isdecimal() else MAX_DOCKER_JOBS


def epoch(timestamp: str) -> float:
    """GitHub's `2026-12-21T21:46:29Z` as a Unix time (Python 3.10 cannot read the Z)."""
    return dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()


def is_hosted(job: dict[str, object]) -> bool:
    labels = job.get("labels")
    return isinstance(labels, list) and any(
        str(label).startswith(HOSTED_LABELS) for label in labels
    )


def never_started(job: dict[str, object]) -> bool:
    """A hosted job that failed without a runner or a single step: GitHub may have refused to start it."""
    return (
        is_hosted(job)
        and job.get("conclusion") == "failure"
        and not job.get("runner_name")
        and not job.get("steps")
    )


def is_stuck(job: dict[str, object], now: float) -> bool:
    created = job.get("created_at")
    if not (
        is_hosted(job) and job.get("status") == "queued" and isinstance(created, str)
    ):
        return False
    return now - epoch(created) >= STUCK_AFTER_S


def hosted_trouble(
    jobs_by_run: dict[int, list[dict[str, object]]],
    refused: Callable[[int], bool],
    now: float,
) -> tuple[list[int], list[int]]:
    """Runs with hosted jobs GitHub refused to start, and runs with hosted jobs stuck in the queue."""
    blocked, stuck = [], []
    for run_id, jobs in jobs_by_run.items():
        if any(never_started(job) and refused(int(str(job["id"]))) for job in jobs):
            blocked.append(run_id)
        elif any(is_stuck(job, now) for job in jobs):
            stuck.append(run_id)
    return blocked, stuck


def rescue_label(
    jobs: dict[str, list[float]],
    online: set[str],
    served: set[str],
    absent_since: dict[str, float],
    now: float,
) -> str | None:
    """The contributor label whose oldest job waited too long while its author's own PC did not answer.

    `online` holds the names of the runners online now and `served` the labels this PC serves anyway.
    `absent_since` is the caller's memory between passes: when each author was first seen without a runner.
    """
    overdue = []
    for label, queued_at in jobs.items():
        if not label.startswith(CONTRIBUTOR_PREFIX) or label in served:
            continue
        own_runners = f"hz-{label.removeprefix(CONTRIBUTOR_PREFIX)}-ci-"
        if any(runner.lower().startswith(own_runners) for runner in online):
            absent_since.pop(label, None)
            continue
        absent = now - absent_since.setdefault(label, now)
        if absent >= ABSENT_S and now - min(queued_at) >= RESCUE_AFTER_S:
            overdue.append((min(queued_at), label))
    for label in set(absent_since) - set(jobs):
        del absent_since[label]
    return min(overdue)[1] if overdue else None


def departed(runners: dict[str, dict[str, object]], members: set[str]) -> list[str]:
    """Offline runners whose PC belongs to someone who is no longer a collaborator."""
    gone = []
    for runner_name, runner in runners.items():
        match = re.fullmatch(r"hz-(.+)-(?:ci|wsl|light|rescue)-\d+-runner", runner_name)
        if match and runner.get("status") == "offline" and match.group(1).lower() not in members:
            gone.append(runner_name)
    return gone


def name(pool: Pool, index: int, part: str) -> str:
    """Container and volume names: hz-octocat-ci-2-runner, hz-octocat-ci-2-work, …"""
    return "-".join(filter(None, ("hz", pool.owner, pool.key or pool.label, str(index), part)))


def dind_command(pool: Pool, index: int) -> list[str]:
    return [
        "docker", "run", "-d", "--privileged", "--name", name(pool, index, "dind"),
        "-v", f"{name(pool, index, 'docker')}:/var/lib/docker",
        "-v", f"{name(pool, index, 'work')}:{WORK}",
        "-v", f"{name(pool, index, 'sock')}:{SOCKET_DIR}",
        # `dind` prepares cgroup v2 for containers that run systemd (the preview job's kind node), then runs dockerd.
        "--entrypoint", "dind", DIND_IMAGE, "dockerd",
        f"--host=unix://{SOCKET_DIR}/docker.sock", f"--group={DOCKER_GID}",
    ]  # fmt: skip


def runner_command(pool: Pool, index: int, jitconfig: str) -> list[str]:
    command = [
        "docker",
        "run",
        "-d",
        "--name",
        name(pool, index, "runner"),
        "-v",
        f"{name(pool, index, 'work')}:{WORK}",
    ]
    if pool.docker:
        command += [
            "--network", f"container:{name(pool, index, 'dind')}",
            "-v", f"{name(pool, index, 'sock')}:{SOCKET_DIR}",
            "-e", f"DOCKER_HOST=unix://{SOCKET_DIR}/docker.sock",
        ]  # fmt: skip
    if pool.author:
        # infra/runner/job_guard.py refuses a job of anyone else's pull request before its first step.
        command += ["-e", f"HORIZON_PR_AUTHOR={pool.author}"]
    return [*command, IMAGE, "./run.sh", "--jitconfig", jitconfig]


def clean_command(pool: Pool, index: int) -> list[str]:
    """Empty the slot's work folder except the tool cache, and hand it to the runner user."""
    script = f"find {WORK} -mindepth 1 -maxdepth 1 ! -name _tool -exec rm -rf {{}} +; chown 1001:1001 {WORK}"
    work = f"{name(pool, index, 'work')}:{WORK}"
    return [
        "docker",
        "run",
        "--rm",
        "--user",
        "root",
        "-v",
        work,
        "--entrypoint",
        "sh",
        IMAGE,
        "-c",
        script,
    ]


# --- plumbing -------------------------------------------------------------------------------------------------


def succeeds(command: list[str]) -> bool:
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


def delete_runner(repo: str, runner: dict[str, object]) -> bool:
    return succeeds(["gh", "api", "-X", "DELETE", f"repos/{repo}/actions/runners/{runner['id']}"])


def runs_a_job(container: str) -> bool:
    """Whether a runner container is on a job, without asking GitHub: the runner starts a worker for each job."""
    result = subprocess.run(["docker", "top", container], capture_output=True, text=True, check=False)
    return "Runner.Worker" in result.stdout


def run(command: list[str], *, check: bool = True) -> str:
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        # Never echo the command: a runner command carries its one-time JIT config.
        raise RuntimeError(
            f"{command[0]} {command[1]} failed: {result.stderr.strip()[:300]}"
        )
    return result.stdout


class ApiCalls:
    """Counts a pass's API calls, so a long queue slows the polling down instead of using up the hourly limit."""

    count = 0


def pause(calls: int, interval: float, elapsed: float = 0.0) -> float:
    """Seconds to wait after a pass that made `calls` API calls and took `elapsed` seconds."""
    return max(max(interval, calls * GH_CALL_S) - elapsed, 1.0)


def gh_json(*args: str) -> object:
    ApiCalls.count += 1
    return json.loads(run(["gh", "api", *args]) or "null")


def repo_role(repo: str) -> Literal["admin", "write", "none"] | None:
    """The owner's access to the repository; None when GitHub could not be asked (offline, expired login)."""
    ApiCalls.count += 1
    result = subprocess.run(["gh", "api", f"repos/{repo}"], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        # A private repository answers 404 to people without access.
        return "none" if "HTTP 404" in result.stderr else None
    permissions = json.loads(result.stdout).get("permissions", {})
    if permissions.get("admin"):
        return "admin"
    return "write" if permissions.get("push") else "none"


def repo_private(repo: str) -> bool | None:
    """Whether the repository is private now; None when GitHub gave no clear answer."""
    ApiCalls.count += 1
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}", "--jq", ".private"], capture_output=True, text=True, check=False
    )
    return {"true": True, "false": False}.get(result.stdout.strip()) if result.returncode == 0 else None


def sources_version(repo: str) -> str:
    """The newest commit on `main` of each folder the service is installed from."""
    commits = [gh_json(f"repos/{repo}/commits?sha=main&per_page=1&path={path}") for path in SOURCES]
    return " ".join(str(found[0]["sha"]) for found in commits if isinstance(found, list) and found)


def queued_jobs(repo: str) -> dict[str, list[float]]:
    """When each queued job was queued, per runner label (lower case), across every queued or in-progress run."""
    waiting: dict[str, list[float]] = {}
    run_ids = []
    for status in ("queued", "in_progress"):
        runs = gh_json(f"repos/{repo}/actions/runs?status={status}&per_page=50")
        run_ids += [found["id"] for found in runs.get("workflow_runs", [])] if isinstance(runs, dict) else []

    def jobs_of(run_id: int) -> object:
        return gh_json(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")

    # Side by side: one after the other, a queue of 25 runs took half a minute to read.
    with ThreadPoolExecutor(max_workers=6) as pool:
        answers = list(pool.map(jobs_of, run_ids))
    for jobs in answers:
        for job in jobs.get("jobs", []) if isinstance(jobs, dict) else []:
            if job.get("status") == "queued":
                queued_at = epoch(job["created_at"])
                for label in job.get("labels", []):
                    waiting.setdefault(label.lower(), []).append(queued_at)
    return waiting


def registered_runners(repo: str) -> dict[str, dict[str, object]]:
    data = gh_json(f"repos/{repo}/actions/runners?per_page=100")
    return (
        {r["name"]: r for r in data.get("runners", [])}
        if isinstance(data, dict)
        else {}
    )


def containers() -> dict[str, str]:
    """Container name → state ("running", "exited", …) for every hz-* container."""
    out = run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            "name=^hz-",
            "--format",
            "{{.Names}}\t{{.State}}",
        ]
    )
    return dict(line.split("\t", 1) for line in out.splitlines() if "\t" in line)


def resources() -> Resources:
    lines = Path("/proc/meminfo").read_text(encoding="ascii").splitlines()
    meminfo = dict(line.split(":", 1) for line in lines)
    return Resources(
        mem_available_mb=int(meminfo["MemAvailable"].split()[0]) // 1024,
        load1=os.getloadavg()[0],
        cpus=os.cpu_count() or 1,
    )


@dataclass
class Autoscaler:
    repo: str
    pools: tuple[Pool, ...] = ()  # set from the owner's role (pools_for)
    dry_run: bool = False
    owner: str = ""
    admin: bool = False
    private: bool | None = None  # the repository's visibility, when GitHub last told
    access_misses: int = 0
    checked_access_at: float = 0.0
    maintained_at: float = field(default_factory=time.time)
    absent_since: dict[str, float] = field(default_factory=dict)
    idle_since: dict[str, float] = field(default_factory=dict)
    free_since: dict[str, float] = field(default_factory=dict)
    local: bool = False  # jobs are routed to the local pools (HORIZON_RUNNER is set)
    checked_hosted_at: float = 0.0
    to_rerun: dict[int, bool] = field(
        default_factory=dict
    )  # run id → re-run the whole run (it was cancelled)

    def check_access(self, now: float) -> bool:
        """Follow the owner's role. False once they have had no write access for several checks in a row."""
        if self.checked_access_at and now - self.checked_access_at < CHECK_ACCESS_EVERY_S:
            return self.access_misses < LOST_ACCESS_CHECKS
        role = repo_role(self.repo)
        if role is None:
            if not self.pools:
                raise RuntimeError("GitHub did not answer: is `gh` logged in?")
            return True  # keep the last known role; ask again on the next pass
        if not self.owner:
            user = gh_json("user")
            self.owner = str(user["login"]) if isinstance(user, dict) else ""
        self.checked_access_at = now
        if role == "none":
            self.access_misses += 1
            log.warning("no write access to %s (check %d of %d)", self.repo, self.access_misses, LOST_ACCESS_CHECKS)
            return self.access_misses < LOST_ACCESS_CHECKS
        self.access_misses = 0
        self.admin = role == "admin"
        self.pools = pools_for(self.owner, self.admin)
        return True

    def may_run_jobs(self) -> bool | None:
        """Only for a private repository: strangers can open pull requests on a public one (issue #345).

        None when GitHub does not say now but the repository was private before: start nothing and remove nothing.
        """
        answer = repo_private(self.repo)
        if answer is None:
            log.warning("GitHub did not say whether %s is private: starting no runner", self.repo)
            return None if self.private else False
        if answer != self.private:
            log.info("%s is %s", self.repo, "private: taking jobs" if answer else "public: GitHub's runners take the jobs")
        self.private = answer
        return answer

    def stand_by(self, now: float) -> None:
        """Remove this PC's waiting runners; one on a job finishes it. The service stays up and up to date."""
        runners = registered_runners(self.repo)
        self.drop_unserved((), containers(), runners)
        self.try_to_maintain(runners, now)

    def leave(self) -> None:
        """Let running jobs finish, then remove everything this service created and disable it."""
        mine = [c for c in containers() if c.startswith(f"hz-{self.owner}-")] if self.owner else []
        if any(c.endswith("-runner") and runs_a_job(c) for c in mine):
            return
        log.warning("access to %s is gone: removing the runners and stopping", self.repo)
        if self.dry_run:
            return
        if mine:
            run(["docker", "rm", "-f", *mine], check=False)
            volumes = run(["docker", "volume", "ls", "-q", "--filter", f"name=^hz-{self.owner}-"], check=False)
            if volumes.split():
                run(["docker", "volume", "rm", *volumes.split()], check=False)
        run(["systemctl", "--user", "disable", "--now", "--no-block", "horizon-runners.service"], check=False)

    def maintain(self, runners: dict[str, dict[str, object]], now: float) -> None:
        """Hourly: drop the registrations of people who left (admins), and update from `main` between jobs."""
        if now - self.maintained_at < MAINTAIN_EVERY_S:
            return
        if self.admin:
            ApiCalls.count += 1
            people = f"repos/{self.repo}/collaborators?per_page=100"
            members = set(run(["gh", "api", "--paginate", people, "--jq", ".[].login"]).lower().split())
            for runner_name in departed(runners, members) if members else []:
                log.info("removing %s: its owner left", runner_name)
                if not self.dry_run:
                    delete_runner(self.repo, runners[runner_name])
        if (HOME / "pinned").exists():
            self.maintained_at = now
            return
        latest = sources_version(self.repo)
        installed = HOME / "version"
        if latest and (not installed.exists() or installed.read_text(encoding="utf-8").strip() != latest):
            if any(r.get("busy") for n, r in runners.items() if n.startswith(f"hz-{self.owner}-")):
                return  # try again on the next pass
            self.maintained_at = now  # a failed update waits an hour, too
            self.update(latest)
        self.maintained_at = now

    def try_to_maintain(self, runners: dict[str, dict[str, object]], now: float) -> None:
        try:
            self.maintain(runners, now)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError, tarfile.TarError):
            log.exception("maintenance failed; trying again in an hour")
            self.maintained_at = now

    def update(self, version: str) -> None:
        log.info("updating from main (%s)", version)
        if self.dry_run:
            return
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "main.tar.gz"
            with archive.open("wb") as target:
                subprocess.run(["gh", "api", f"repos/{self.repo}/tarball/main"], stdout=target, check=True)
            with tarfile.open(archive) as tar:
                tar.extractall(folder, filter="data")
            (root,) = (path for path in Path(folder).iterdir() if path.is_dir())
            # The last thing install.sh does is restart this service.
            environment = {**os.environ, "HORIZON_RUNNER_VERSION": version}
            subprocess.run(["bash", str(root / "infra/runner/install.sh")], env=environment, check=True)

    def rescue_pool(
        self,
        jobs: dict[str, list[float]],
        states: dict[str, str],
        runners: dict[str, dict[str, object]],
        now: float,
    ) -> Pool:
        """One slot for the checks of authors whose own PC is not answering. It keeps its label while it is in use."""
        pool = Pool(CONTRIBUTOR_PREFIX, max_slots=1, owner=self.owner, key="rescue")
        online = {n for n, r in runners.items() if r.get("status") == "online"}
        label = rescue_label(jobs, online, {p.label.lower() for p in self.pools}, self.absent_since, now)
        runner_name = name(pool, 1, "runner")
        if states.get(runner_name) == "running":
            labels = runners.get(runner_name, {}).get("labels")
            in_use = [str(found["name"]) for found in labels] if isinstance(labels, list) else []
            label = next((found for found in in_use if found.startswith(CONTRIBUTOR_PREFIX)), label)
        return replace(pool, label=label or CONTRIBUTOR_PREFIX)

    def check_hosted(self, now: float) -> None:
        """Fail over to the local pools when hosted runners are unavailable; re-run what could not start."""
        if now - self.checked_hosted_at < CHECK_HOSTED_EVERY_S:
            return
        self.checked_hosted_at = now
        self.local = succeeds(
            ["gh", "variable", "get", "HORIZON_RUNNER", "--repo", self.repo]
        )
        if not self.local:
            since = dt.datetime.fromtimestamp(now - 1800, dt.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            runs = gh_json(
                f"repos/{self.repo}/actions/runs?created=>={since}&per_page=50"
            )
            jobs_by_run: dict[int, list[dict[str, object]]] = {}
            for workflow_run in (
                runs.get("workflow_runs", []) if isinstance(runs, dict) else []
            ):
                if workflow_run.get("conclusion") in ("failure", None):
                    jobs = gh_json(
                        f"repos/{self.repo}/actions/runs/{workflow_run['id']}/jobs?filter=latest"
                    )
                    jobs_by_run[workflow_run["id"]] = (
                        jobs.get("jobs", []) if isinstance(jobs, dict) else []
                    )
            blocked, stuck = hosted_trouble(jobs_by_run, self.refused, now)
            if blocked or stuck:
                self.fail_over(blocked, stuck)
        self.rerun_pending()

    def refused(self, job_id: int) -> bool:
        notes = gh_json(f"repos/{self.repo}/check-runs/{job_id}/annotations")
        return isinstance(notes, list) and any(
            NOT_STARTED in str(n.get("message", "")) for n in notes
        )

    def fail_over(self, blocked: list[int], stuck: list[int]) -> None:
        log.warning(
            "hosted runners unavailable (%d runs refused, %d stuck in the queue); switching to the local runners",
            len(blocked),
            len(stuck),
        )
        if self.dry_run:
            return
        for variable, label in LOCAL_VARIABLES.items():
            run(
                [
                    "gh",
                    "variable",
                    "set",
                    variable,
                    "--body",
                    label,
                    "--repo",
                    self.repo,
                ]
            )
        self.local = True
        for run_id in stuck:
            run(["gh", "run", "cancel", str(run_id), "--repo", self.repo], check=False)
            self.to_rerun[run_id] = True
        for run_id in blocked:
            self.to_rerun[run_id] = False

    def rerun_pending(self) -> None:
        for run_id, whole in list(self.to_rerun.items()):
            status = gh_json(f"repos/{self.repo}/actions/runs/{run_id}")
            if isinstance(status, dict) and status.get("status") == "completed":
                command = ["gh", "run", "rerun", str(run_id), "--repo", self.repo]
                run(command if whole else [*command, "--failed"], check=False)
                log.info("re-ran run %s on the local runners", run_id)
                del self.to_rerun[run_id]

    def slots(
        self,
        pool: Pool,
        states: dict[str, str],
        runners: dict[str, dict[str, object]],
        now: float,
    ) -> list[Slot]:
        slots = []
        for index in range(1, pool.max_slots + 1):
            runner_name = name(pool, index, "runner")
            state: RunnerState = "none"
            if states.get(runner_name) == "running":
                registered = runners.get(runner_name)
                if registered is None or registered.get("status") != "online":
                    state = "starting"
                else:
                    state = "busy" if registered.get("busy") else "idle"
            if state == "idle":
                self.idle_since.setdefault(runner_name, now)
            else:
                self.idle_since.pop(runner_name, None)
            if state == "none":
                self.free_since.setdefault(runner_name, now)
            else:
                self.free_since.pop(runner_name, None)
            slots.append(
                Slot(
                    index,
                    state,
                    self.idle_since.get(runner_name),
                    states.get(name(pool, index, "dind")) == "running",
                    self.free_since.get(runner_name),
                )
            )
        return slots

    def tidy(self, pool: Pool, states: dict[str, str]) -> None:
        """Remove runners that finished their job (or crashed) and empty their work folders."""
        for index in range(1, pool.max_slots + 1):
            runner_name = name(pool, index, "runner")
            if runner_name in states and states[runner_name] != "running":
                log.info("%s finished; cleaning its slot", runner_name)
                if not self.dry_run:
                    run(["docker", "rm", "-f", runner_name], check=False)
                    run(clean_command(pool, index), check=False)
                states.pop(runner_name)

    def drop_unserved(
        self, pools: tuple[Pool, ...], states: dict[str, str], runners: dict[str, dict[str, object]]
    ) -> None:
        """Remove this PC's slots outside `pools`: its owner was an admin, or the repository is public.

        A running job finishes first.
        """
        served = {name(p, i, "") for p in pools for i in range(1, p.max_slots + 1)}
        mine = {c.rpartition("-")[0] for c in states if c.startswith(f"hz-{self.owner}-")}
        for slot in sorted(mine - served):
            runner_name = f"{slot}-runner"
            if self.dry_run or (states.get(runner_name) == "running" and runs_a_job(runner_name)):
                continue
            if runner_name in runners and not delete_runner(self.repo, runners[runner_name]):
                continue  # GitHub refuses when the runner has just taken a job
            log.info("removing %s: this PC does not serve its pool now", slot)
            for part in ("runner", "dind"):
                if states.pop(f"{slot}-{part}", None):
                    run(["docker", "rm", "-f", f"{slot}-{part}"], check=False)

    def start(
        self, pool: Pool, index: int, states: dict[str, str], runners: dict[str, dict[str, object]]
    ) -> None:
        runner_name = name(pool, index, "runner")
        log.info("starting %s", runner_name)
        if self.dry_run:
            return
        if runner_name in runners:
            # The PC went off with this runner registered: GitHub refuses a second one with the same name.
            delete_runner(self.repo, runners[runner_name])
        run(clean_command(pool, index), check=False)
        if pool.docker and states.get(name(pool, index, "dind")) != "running":
            run(["docker", "rm", "-f", name(pool, index, "dind")], check=False)
            run(dind_command(pool, index))
            self.wait_for_daemon(pool, index)
        config = gh_json(
            "-X", "POST", f"repos/{self.repo}/actions/runners/generate-jitconfig",
            "-f", f"name={runner_name}", "-F", "runner_group_id=1", "-f", f"labels[]={pool.label}", "-f", "work_folder=_work",
        )  # fmt: skip
        jitconfig = config["encoded_jit_config"] if isinstance(config, dict) else ""
        run(runner_command(pool, index, str(jitconfig)))

    def wait_for_daemon(self, pool: Pool, index: int) -> None:
        dind = name(pool, index, "dind")
        for _ in range(60):
            if succeeds(
                [
                    "docker",
                    "exec",
                    dind,
                    "docker",
                    "-H",
                    f"unix://{SOCKET_DIR}/docker.sock",
                    "info",
                ]
            ):
                return
            time.sleep(1)
        raise RuntimeError(f"{dind} did not start")

    def retire(
        self, pool: Pool, index: int, runners: dict[str, dict[str, object]]
    ) -> None:
        runner_name = name(pool, index, "runner")
        registered = runners.get(runner_name)
        log.info("retiring idle %s", runner_name)
        if self.dry_run or registered is None:
            return
        # GitHub refuses to remove a runner that has just taken a job; then it stays and finishes the job.
        if delete_runner(self.repo, registered):
            run(["docker", "rm", "-f", runner_name], check=False)

    def stop_dind(self, pool: Pool, index: int) -> None:
        log.info("stopping idle %s", name(pool, index, "dind"))
        if not self.dry_run:
            run(["docker", "rm", "-f", name(pool, index, "dind")], check=False)

    def step(self) -> None:
        now = time.time()
        if not self.check_access(now):
            self.leave()
            return
        may_run = self.may_run_jobs()
        if not may_run:
            if may_run is False:
                self.stand_by(now)
            return
        if self.admin:
            self.check_hosted(now)
        queued = queued_jobs(self.repo)
        runners = registered_runners(self.repo)
        self.try_to_maintain(runners, now)
        states = containers()
        machine = resources()
        pools = self.pools
        if self.admin:
            pools = (*pools, self.rescue_pool(queued, states, runners, now))
        self.drop_unserved(pools, states, runners)
        docker_runners = {name(p, i, "runner") for p in pools if p.docker for i in range(1, p.max_slots + 1)}
        room = docker_job_limit(os.environ) - sum(states.get(runner) == "running" for runner in docker_runners)
        for pool in pools:
            if not self.local:
                pool = replace(
                    pool, min_idle=0
                )  # hosted runners take the jobs: keep nothing warm
            self.tidy(pool, states)
            decision = decide(
                pool,
                len(queued.get(pool.label.lower(), [])),
                self.slots(pool, states, runners, now),
                machine,
                now,
                room if pool.docker else None,
            )
            for index in decision.retire:
                self.retire(pool, index, runners)
            for index in decision.stop_dind:
                self.stop_dind(pool, index)
            for index in decision.start:
                try:
                    self.start(pool, index, states, runners)
                except RuntimeError as error:
                    log.error("%s did not start: %s", name(pool, index, "runner"), error)
                    continue  # the other pools still get their turn
                room -= pool.docker
                machine = Resources(
                    machine.mem_available_mb - pool.mem_per_job_mb,
                    machine.load1,
                    machine.cpus,
                )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--repo", required=True, help="OWNER/REPO")
    parser.add_argument(
        "--interval", type=float, default=15.0, help="seconds between passes"
    )
    parser.add_argument("--once", action="store_true", help="one pass, then exit")
    parser.add_argument(
        "--dry-run", action="store_true", help="log what would happen, change nothing"
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    scaler = Autoscaler(args.repo, dry_run=args.dry_run)
    while True:
        ApiCalls.count = 0
        started = time.monotonic()
        try:
            scaler.step()
        except Exception:
            log.exception("pass failed; retrying")
        if args.once:
            return
        time.sleep(pause(ApiCalls.count, args.interval, time.monotonic() - started))


if __name__ == "__main__":
    main()
