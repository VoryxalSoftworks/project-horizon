"""Autoscaler for the self-hosted CI runners (docs/04-operations/self-hosted-runner.md, issue #221).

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

Standard library only. GitHub is reached through the operator's `gh` login and Docker through its CLI; no token is
stored or printed. `decide()` holds the policy and is unit-tested; the rest is plumbing.

    python3 autoscale.py --repo OWNER/REPO [--once] [--dry-run]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import subprocess
import time
from collections.abc import Callable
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


POOLS = (
    # Two at most: three saturated a 4-core PC until WSL stopped answering.
    Pool("horizon-wsl", max_slots=2),
    Pool(
        "horizon-wsl-light", max_slots=2, min_idle=1, docker=False, mem_per_job_mb=300
    ),
)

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
    pool: Pool, queued: int, slots: list[Slot], resources: Resources, now: float
) -> Decision:
    """What to do for one pool, given its queued jobs, its slots and the machine's headroom."""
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
    return now - dt.datetime.fromisoformat(created).timestamp() >= STUCK_AFTER_S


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


def name(pool: Pool, index: int, part: str) -> str:
    """Container and volume names: hz-horizon-wsl-2-runner, hz-horizon-wsl-2-work, …"""
    return f"hz-{pool.label}-{index}-{part}"


def dind_command(pool: Pool, index: int) -> list[str]:
    return [
        "docker", "run", "-d", "--privileged", "--name", name(pool, index, "dind"),
        "-v", f"{name(pool, index, 'docker')}:/var/lib/docker",
        "-v", f"{name(pool, index, 'work')}:{WORK}",
        "-v", f"{name(pool, index, 'sock')}:{SOCKET_DIR}",
        "--entrypoint", "dockerd", DIND_IMAGE,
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


def run(command: list[str], *, check: bool = True) -> str:
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        # Never echo the command: a runner command carries its one-time JIT config.
        raise RuntimeError(
            f"{command[0]} {command[1]} failed: {result.stderr.strip()[:300]}"
        )
    return result.stdout


def gh_json(*args: str) -> object:
    return json.loads(run(["gh", "api", *args]) or "null")


def queued_jobs(repo: str) -> dict[str, int]:
    """Queued jobs per runner label, across every queued or in-progress run."""
    counts: dict[str, int] = {}
    for status in ("queued", "in_progress"):
        runs = gh_json(f"repos/{repo}/actions/runs?status={status}&per_page=50")
        for workflow_run in (
            runs.get("workflow_runs", []) if isinstance(runs, dict) else []
        ):
            jobs = gh_json(
                f"repos/{repo}/actions/runs/{workflow_run['id']}/jobs?filter=latest&per_page=100"
            )
            for job in jobs.get("jobs", []) if isinstance(jobs, dict) else []:
                if job.get("status") == "queued":
                    for label in job.get("labels", []):
                        counts[label] = counts.get(label, 0) + 1
    return counts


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
    pools: tuple[Pool, ...] = POOLS
    dry_run: bool = False
    idle_since: dict[str, float] = field(default_factory=dict)
    free_since: dict[str, float] = field(default_factory=dict)
    local: bool = False  # jobs are routed to the local pools (HORIZON_RUNNER is set)
    checked_hosted_at: float = 0.0
    to_rerun: dict[int, bool] = field(
        default_factory=dict
    )  # run id → re-run the whole run (it was cancelled)

    def check_hosted(self, now: float) -> None:
        """Fail over to the local pools when hosted runners are unavailable; re-run what could not start."""
        if now - self.checked_hosted_at < CHECK_HOSTED_EVERY_S:
            return
        self.checked_hosted_at = now
        self.local = succeeds(
            ["gh", "variable", "get", "HORIZON_RUNNER", "--repo", self.repo]
        )
        if not self.local:
            since = dt.datetime.fromtimestamp(now - 1800, dt.UTC).strftime(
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

    def start(self, pool: Pool, index: int, states: dict[str, str]) -> None:
        runner_name = name(pool, index, "runner")
        log.info("starting %s", runner_name)
        if self.dry_run:
            return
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
        if succeeds(
            [
                "gh",
                "api",
                "-X",
                "DELETE",
                f"repos/{self.repo}/actions/runners/{registered['id']}",
            ]
        ):
            run(["docker", "rm", "-f", runner_name], check=False)

    def stop_dind(self, pool: Pool, index: int) -> None:
        log.info("stopping idle %s", name(pool, index, "dind"))
        if not self.dry_run:
            run(["docker", "rm", "-f", name(pool, index, "dind")], check=False)

    def step(self) -> None:
        now = time.time()
        self.check_hosted(now)
        queued = queued_jobs(self.repo)
        runners = registered_runners(self.repo)
        states = containers()
        machine = resources()
        for pool in self.pools:
            if not self.local:
                pool = replace(
                    pool, min_idle=0
                )  # hosted runners take the jobs: keep nothing warm
            self.tidy(pool, states)
            decision = decide(
                pool,
                queued.get(pool.label, 0),
                self.slots(pool, states, runners, now),
                machine,
                now,
            )
            for index in decision.retire:
                self.retire(pool, index, runners)
            for index in decision.stop_dind:
                self.stop_dind(pool, index)
            for index in decision.start:
                self.start(pool, index, states)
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
        try:
            scaler.step()
        except Exception:
            log.exception("pass failed; retrying")
        if args.once:
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
