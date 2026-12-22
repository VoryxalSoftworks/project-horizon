"""The autoscaler's policy (issue #221): `decide()` and the container commands it runs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import autoscale as a
import pytest

POOL = a.Pool(
    "horizon-wsl",
    max_slots=3,
    mem_per_job_mb=1500,
    idle_timeout_s=300,
    dind_idle_timeout_s=900,
)
LIGHT = a.Pool(
    "horizon-wsl-light", max_slots=2, min_idle=1, docker=False, mem_per_job_mb=300
)
ROOMY = a.Resources(mem_available_mb=8000, load1=0.5, cpus=4)
NOW = 10_000.0


def free(*indexes: int, dind: bool = False, since: float | None = NOW) -> list[a.Slot]:
    return [a.Slot(i, "none", dind_running=dind, free_since=since) for i in indexes]


def test_starts_one_runner_per_queued_job() -> None:
    decision = a.decide(POOL, queued=2, slots=free(1, 2, 3), resources=ROOMY, now=NOW)
    assert decision.start == [1, 2]


def test_counts_runners_already_waiting() -> None:
    slots = [a.Slot(1, "starting"), a.Slot(2, "idle", idle_since=NOW), *free(3)]
    assert a.decide(POOL, queued=2, slots=slots, resources=ROOMY, now=NOW).start == []
    assert a.decide(POOL, queued=3, slots=slots, resources=ROOMY, now=NOW).start == [3]


def test_caps_at_pool_maximum() -> None:
    decision = a.decide(POOL, queued=9, slots=free(1, 2, 3), resources=ROOMY, now=NOW)
    assert decision.start == [1, 2, 3]


def test_prefers_slots_with_a_warm_daemon() -> None:
    slots = [*free(1), *free(2, dind=True)]
    assert a.decide(POOL, queued=1, slots=slots, resources=ROOMY, now=NOW).start == [2]


def test_holds_back_when_memory_is_short() -> None:
    tight = a.Resources(
        mem_available_mb=2000, load1=0.5, cpus=4
    )  # room for one 1.5 GB job
    slots = [a.Slot(1, "busy"), *free(2, 3)]
    assert a.decide(POOL, queued=3, slots=slots, resources=tight, now=NOW).start == [2]


def test_holds_back_under_load_but_never_starves() -> None:
    busy_machine = a.Resources(mem_available_mb=8000, load1=9.0, cpus=4)
    with_work = [a.Slot(1, "busy"), *free(2, 3)]
    assert (
        a.decide(POOL, queued=2, slots=with_work, resources=busy_machine, now=NOW).start
        == []
    )
    starving = free(1, 2, 3)
    assert a.decide(
        POOL, queued=2, slots=starving, resources=busy_machine, now=NOW
    ).start == [1]


def test_keeps_min_idle_warm() -> None:
    assert a.decide(
        LIGHT, queued=0, slots=free(1, 2), resources=ROOMY, now=NOW
    ).start == [1]
    warm = [a.Slot(1, "idle", idle_since=NOW - 3600), *free(2)]
    decision = a.decide(LIGHT, queued=0, slots=warm, resources=ROOMY, now=NOW)
    assert decision.start == [] and decision.retire == []


def test_keeps_min_idle_warm_even_under_load() -> None:
    busy_machine = a.Resources(mem_available_mb=8000, load1=9.0, cpus=4)
    assert a.decide(
        LIGHT, queued=0, slots=free(1, 2), resources=busy_machine, now=NOW
    ).start == [1]


def test_retires_idle_runners_after_timeout() -> None:
    slots = [
        a.Slot(1, "idle", idle_since=NOW - 301),
        a.Slot(2, "idle", idle_since=NOW - 10),
        *free(3),
    ]
    assert a.decide(POOL, queued=0, slots=slots, resources=ROOMY, now=NOW).retire == [1]
    assert a.decide(POOL, queued=1, slots=slots, resources=ROOMY, now=NOW).retire == [1]
    assert a.decide(POOL, queued=2, slots=slots, resources=ROOMY, now=NOW).retire == []


def test_stops_idle_daemons() -> None:
    slots = [
        *free(1, dind=True, since=NOW - 901),
        *free(2, dind=True, since=NOW - 60),
        a.Slot(3, "busy"),
    ]
    assert a.decide(
        POOL, queued=0, slots=slots, resources=ROOMY, now=NOW
    ).stop_dind == [1]


def test_does_not_stop_a_daemon_it_is_about_to_use() -> None:
    slots = free(1, dind=True, since=NOW - 901)
    decision = a.decide(POOL, queued=1, slots=slots, resources=ROOMY, now=NOW)
    assert decision.start == [1] and decision.stop_dind == []


def test_docker_slot_command_shares_the_daemon_network() -> None:
    command = a.runner_command(POOL, 2, "CONFIG")
    assert command[command.index("--network") + 1] == "container:hz-horizon-wsl-2-dind"
    assert "DOCKER_HOST=unix:///var/run/dind/docker.sock" in command
    assert "hz-horizon-wsl-2-work:/home/runner/_work" in command
    assert command[-3:] == ["./run.sh", "--jitconfig", "CONFIG"]
    dind = a.dind_command(POOL, 2)
    assert dind[dind.index("--entrypoint") + 1] == "dind" and a.DIND_IMAGE in dind[:-1]
    assert dind[dind.index(a.DIND_IMAGE) + 1] == "dockerd"  # after `dind` has prepared cgroup v2 for kind
    assert "--privileged" in dind and "hz-horizon-wsl-2-work:/home/runner/_work" in dind
    assert "--host=unix:///var/run/dind/docker.sock" in dind
    assert not any(arg.startswith("--host=tcp") for arg in dind)


def test_light_slot_has_no_docker() -> None:
    command = a.runner_command(LIGHT, 1, "CONFIG")
    assert "--network" not in command and not any(
        "DOCKER_HOST" in arg for arg in command
    )


def test_slots_follow_registration_and_container_state() -> None:
    scaler = a.Autoscaler("o/r", pools=(POOL,))
    states = {
        "hz-horizon-wsl-1-runner": "running",
        "hz-horizon-wsl-2-runner": "running",
        "hz-horizon-wsl-3-dind": "running",
    }
    runners = {"hz-horizon-wsl-2-runner": {"id": 7, "status": "online", "busy": True}}
    slots = scaler.slots(POOL, states, runners, NOW)
    assert [s.runner for s in slots] == ["starting", "busy", "none"]
    assert slots[2].dind_running and slots[2].free_since == NOW


# --- hosted first, local as fallback -------------------------------------------------------------------------

REFUSED = {
    "id": 1,
    "labels": ["ubuntu-latest"],
    "status": "completed",
    "conclusion": "failure",
    "runner_name": "",
    "steps": [],
}


def queued_hosted(minutes_ago: float) -> dict[str, object]:
    created = a.dt.datetime.fromtimestamp(NOW - minutes_ago * 60, a.dt.timezone.utc).isoformat()
    return {
        "id": 2,
        "labels": ["ubuntu-latest"],
        "status": "queued",
        "created_at": created,
    }


def test_a_job_github_refused_to_start_triggers_failover() -> None:
    blocked, stuck = a.hosted_trouble(
        {10: [REFUSED]}, refused=lambda job_id: job_id == 1, now=NOW
    )
    assert (blocked, stuck) == ([10], [])


def test_an_ordinary_failure_does_not() -> None:
    ran_and_failed = {
        **REFUSED,
        "runner_name": "GitHub Actions 7",
        "steps": [{"name": "pytest"}],
    }
    assert a.hosted_trouble(
        {10: [ran_and_failed]}, refused=lambda _: True, now=NOW
    ) == ([], [])
    # No runner and no steps, but not GitHub's refusal (cancelled before it started, say).
    assert a.hosted_trouble({10: [REFUSED]}, refused=lambda _: False, now=NOW) == (
        [],
        [],
    )


def test_local_jobs_never_count() -> None:
    local = {**REFUSED, "labels": ["horizon-wsl"]}
    assert a.hosted_trouble({10: [local]}, refused=lambda _: True, now=NOW) == ([], [])


def test_a_hosted_job_stuck_in_the_queue_triggers_failover() -> None:
    assert a.hosted_trouble(
        {11: [queued_hosted(16)]}, refused=lambda _: False, now=NOW
    ) == ([], [11])
    assert a.hosted_trouble(
        {11: [queued_hosted(5)]}, refused=lambda _: False, now=NOW
    ) == ([], [])


# --- one PC per contributor (issue #331) ----------------------------------------------------------------------

LABEL = "horizon-ci-ana"
ONLINE = {"id": 1, "status": "online", "busy": False}


def queued_for(minutes: float, label: str = LABEL) -> dict[str, list[float]]:
    return {label: [NOW - minutes * 60]}


def overdue(jobs: dict[str, list[float]], online: set[str], absent_for: float = 600) -> str | None:
    return a.rescue_label(jobs, online, {"horizon-ci-boss"}, {LABEL: NOW - absent_for}, NOW)


def test_runner_is_registered_for_its_owner() -> None:
    (own,) = a.pools_for("Ana", admin=False)
    assert (own.label, own.author) == ("horizon-ci-Ana", "Ana")
    assert a.name(own, 1, "runner") == "hz-Ana-ci-1-runner"
    assert "HORIZON_PR_AUTHOR=Ana" in a.runner_command(own, 1, "CONFIG")


def test_admin_serves_shared_pools() -> None:
    pools = a.pools_for("boss", admin=True)
    assert [p.label for p in pools] == ["horizon-ci-boss", "horizon-wsl", "horizon-wsl-light"]
    assert {p.owner for p in pools} == {"boss"}
    # The shared pools take any job, so nothing tells their runners to refuse one.
    assert not any("HORIZON_PR_AUTHOR" in arg for p in pools[1:] for arg in a.runner_command(p, 1, "CONFIG"))


def test_runner_names_fit_githubs_limit() -> None:
    longest = "x" * 39  # GitHub's longest login
    names = [a.name(p, 1, "runner") for p in a.pools_for(longest, admin=True)]
    assert max(map(len, names)) <= 64 and len(set(names)) == len(names)


def test_docker_jobs_share_one_limit_per_pc() -> None:
    slots = free(1, 2, 3)
    assert a.decide(POOL, 3, slots, ROOMY, NOW, room=1).start == [1]
    assert a.decide(POOL, 3, slots, ROOMY, NOW, room=0).start == []


def test_admin_rescues_after_ten_minutes() -> None:
    assert overdue(queued_for(11), online=set()) == LABEL
    assert overdue(queued_for(9), online=set()) is None


def test_an_author_whose_pc_answers_is_not_rescued() -> None:
    assert overdue(queued_for(60), online={"hz-Ana-ci-1-runner"}) is None
    # Between two jobs no runner is registered for a moment.
    assert overdue(queued_for(60), online=set(), absent_for=30) is None
    # The rescuer's own runner for that label does not count as the author's.
    assert overdue(queued_for(60), online={"hz-boss-rescue-1-runner"}) == LABEL


def test_rescue_leaves_other_labels_alone_and_takes_the_oldest() -> None:
    jobs = {**queued_for(60, "horizon-wsl"), **queued_for(60, "horizon-ci-boss")}
    assert overdue(jobs, online=set()) is None
    absent = {LABEL: 0.0, "horizon-ci-bia": 0.0}
    jobs = {**queued_for(20), **queued_for(30, "horizon-ci-bia")}
    assert a.rescue_label(jobs, set(), set(), absent, NOW) == "horizon-ci-bia"


def test_rescue_slot_keeps_its_label_while_in_use() -> None:
    scaler = a.Autoscaler("o/r", owner="boss", admin=True, pools=a.pools_for("boss", admin=True))
    runner = {**ONLINE, "labels": [{"name": "self-hosted"}, {"name": LABEL}]}
    pool = scaler.rescue_pool({}, {"hz-boss-rescue-1-runner": "running"}, {"hz-boss-rescue-1-runner": runner}, NOW)
    assert (pool.label, pool.author) == (LABEL, "ana")


def test_departed_owners_lose_their_offline_runners() -> None:
    runners = {
        "hz-Ana-ci-1-runner": {"id": 1, "status": "offline"},
        "hz-bob-ci-1-runner": {"id": 2, "status": "offline"},
        "hz-eve-light-2-runner": {"id": 3, "status": "online"},
        "someone-elses-runner": {"id": 4, "status": "offline"},
    }
    assert a.departed(runners, {"ana"}) == ["hz-bob-ci-1-runner"]


def test_a_long_queue_slows_the_polling() -> None:
    assert a.pause(5, 15.0) == 15.0
    assert a.pause(100, 15.0) * 5000 / 100 >= 3600  # at most 5,000 calls an hour
    assert a.pause(100, 15.0, elapsed=60) == 30.0  # the pass itself counts
    assert a.pause(5, 15.0, elapsed=60) == 1.0


def test_reads_every_queued_job_by_label(monkeypatch: pytest.MonkeyPatch) -> None:
    job = {"status": "queued", "created_at": "1970-01-01T00:01:00Z", "labels": ["horizon-ci-Ana"]}
    answers = {
        "status=queued": {"workflow_runs": [{"id": 1}, {"id": 2}]},
        "status=in_progress": {"workflow_runs": [{"id": 3}]},
        "runs/1/": {"jobs": [job, {**job, "status": "completed"}]},
        "runs/2/": {"jobs": [{**job, "labels": ["horizon-wsl"]}]},
        "runs/3/": {"jobs": [{**job, "created_at": "1970-01-01T00:02:00Z"}]},
    }
    monkeypatch.setattr(a, "gh_json", lambda path: next(v for k, v in answers.items() if k in path))
    assert a.queued_jobs("o/r") == {"horizon-ci-ana": [60, 120], "horizon-wsl": [60]}


def test_errors_never_show_the_jit_config(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = a.subprocess.CompletedProcess([], 1, "", "no space left")
    monkeypatch.setattr(a.subprocess, "run", lambda *args, **kwargs: failed)
    with pytest.raises(RuntimeError) as error:
        a.run(a.runner_command(POOL, 1, "SECRET-CONFIG"))
    assert "SECRET-CONFIG" not in str(error.value)


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The commands a pass runs, recorded instead of executed."""
    ran: list[list[str]] = []
    monkeypatch.setattr(a, "run", lambda command, check=True: ran.append(command) or "")
    monkeypatch.setattr(a, "succeeds", lambda command: ran.append(command) or True)
    monkeypatch.setattr(a, "gh_json", lambda *args: {"login": "Ana", "encoded_jit_config": "CONFIG"})
    return ran


def test_role_decides_the_pools(monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]) -> None:
    scaler = a.Autoscaler("o/r")
    monkeypatch.setattr(a, "repo_role", lambda repo: "write")
    assert scaler.check_access(NOW)
    assert [p.key for p in scaler.pools] == ["ci"]
    monkeypatch.setattr(a, "repo_role", lambda repo: "admin")
    assert scaler.check_access(NOW + 601)
    assert [p.key for p in scaler.pools] == ["ci", "wsl", "light"]


def test_non_admin_never_rescues(monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]) -> None:
    started: list[str] = []
    monkeypatch.setattr(a, "repo_role", lambda repo: "write")
    monkeypatch.setattr(a, "repo_private", lambda repo: True)
    monkeypatch.setattr(a, "queued_jobs", lambda repo: {"horizon-ci-bia": [0.0], "horizon-wsl": [0.0]})
    monkeypatch.setattr(a, "registered_runners", lambda repo: {})
    monkeypatch.setattr(a, "containers", dict)
    monkeypatch.setattr(a, "resources", lambda: ROOMY)
    monkeypatch.setattr(a.Autoscaler, "start", lambda self, pool, *rest: started.append(pool.label))
    scaler = a.Autoscaler("o/r", absent_since={"horizon-ci-bia": 0.0})
    scaler.step()
    assert started == []
    monkeypatch.setattr(a, "repo_role", lambda repo: "admin")
    monkeypatch.setattr(a.Autoscaler, "check_hosted", lambda self, now: None)
    scaler.checked_access_at = 1.0
    scaler.step()
    assert started == ["horizon-wsl", "horizon-ci-bia"]


def test_a_former_admins_shared_slots_are_removed(monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]) -> None:
    states = {"hz-Ana-ci-1-runner": "running", "hz-Ana-light-1-runner": "running", "hz-Ana-wsl-1-runner": "running"}
    monkeypatch.setattr(a, "runs_a_job", lambda container: "wsl" in container)
    scaler = a.Autoscaler("o/r", owner="Ana")
    scaler.drop_unserved(a.pools_for("Ana", admin=False), states, {"hz-Ana-light-1-runner": {**ONLINE, "id": 5}})
    assert commands == [
        ["gh", "api", "-X", "DELETE", "repos/o/r/actions/runners/5"],
        ["docker", "rm", "-f", "hz-Ana-light-1-runner"],
    ]
    assert "hz-Ana-wsl-1-runner" in states  # its job finishes first


def test_failed_maintenance_does_not_stop_the_pass(
    monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]
) -> None:
    def broken(repo: str) -> str:
        raise RuntimeError("gh api failed")

    started: list[str] = []
    monkeypatch.setattr(a, "repo_role", lambda repo: "write")
    monkeypatch.setattr(a, "repo_private", lambda repo: True)
    monkeypatch.setattr(a, "sources_version", broken)
    monkeypatch.setattr(a, "queued_jobs", lambda repo: {"horizon-ci-ana": [0.0]})
    monkeypatch.setattr(a, "registered_runners", lambda repo: {})
    monkeypatch.setattr(a, "containers", dict)
    monkeypatch.setattr(a, "resources", lambda: ROOMY)
    monkeypatch.setattr(a.Autoscaler, "start", lambda self, pool, *rest: started.append(pool.label))
    a.Autoscaler("o/r", maintained_at=0.0).step()
    assert started == ["horizon-ci-Ana"]


def test_reads_githubs_timestamps() -> None:
    assert a.epoch("1970-01-01T00:01:00Z") == 60


def test_a_leftover_registration_is_removed_before_reuse(commands: list[list[str]]) -> None:
    (own,) = a.pools_for("Ana", admin=False)
    states = {"hz-Ana-ci-1-dind": "running"}
    a.Autoscaler("o/r", owner="Ana").start(own, 1, states, {"hz-Ana-ci-1-runner": {"id": 9, "status": "offline"}})
    assert commands[0][-1] == "repos/o/r/actions/runners/9" and "DELETE" in commands[0]


def test_stops_when_access_is_lost(monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]) -> None:
    scaler = a.Autoscaler("o/r", owner="Ana")
    monkeypatch.setattr(a, "repo_role", lambda repo: "none")
    assert [scaler.check_access(NOW + 601 * n) for n in range(3)] == [True, True, False]
    monkeypatch.setattr(a, "containers", lambda: {"hz-Ana-ci-1-runner": "running", "hz-bob-ci-1-runner": "running"})
    monkeypatch.setattr(a, "runs_a_job", lambda container: True)
    scaler.leave()
    assert commands == []  # the job finishes first
    monkeypatch.setattr(a, "runs_a_job", lambda container: False)
    scaler.leave()
    assert ["docker", "rm", "-f", "hz-Ana-ci-1-runner"] in commands
    assert commands[-1][:3] == ["systemctl", "--user", "disable"]


def test_an_unreachable_github_is_not_lost_access(monkeypatch: pytest.MonkeyPatch) -> None:
    scaler = a.Autoscaler("o/r", owner="Ana", pools=a.pools_for("Ana", admin=False))
    monkeypatch.setattr(a, "repo_role", lambda repo: None)
    assert all(scaler.check_access(NOW + 601 * n) for n in range(5))


def test_updates_between_jobs(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    updates: list[str] = []
    monkeypatch.setattr(a, "HOME", tmp_path)
    monkeypatch.setattr(a, "sources_version", lambda repo: "new")
    monkeypatch.setattr(a.Autoscaler, "update", lambda self, version: updates.append(version))
    (tmp_path / "version").write_text("old\n", encoding="utf-8")
    scaler = a.Autoscaler("o/r", owner="Ana", maintained_at=NOW)
    scaler.maintain({}, NOW + 60)
    assert updates == []  # hourly
    scaler.maintain({"hz-Ana-ci-1-runner": {**ONLINE, "busy": True}}, NOW + 3601)
    assert updates == []
    scaler.maintain({"hz-Ana-ci-1-runner": ONLINE}, NOW + 3615)
    assert updates == ["new"]
    (tmp_path / "version").write_text("new\n", encoding="utf-8")
    scaler.maintain({}, NOW + 9000)
    assert updates == ["new"]
    (tmp_path / "version").write_text("old\n", encoding="utf-8")
    (tmp_path / "pinned").touch()
    scaler.maintain({}, NOW + 20_000)
    assert updates == ["new"]


def test_a_slow_pc_can_run_one_docker_job_at_a_time() -> None:
    limits = {"": 2, "1": 1, "2": 2, "0": 1, "9": 2, "many": 2}
    assert {value: a.docker_job_limit({a.DOCKER_JOBS_SETTING: value}) for value in limits} == limits
    assert a.docker_job_limit({}) == a.MAX_DOCKER_JOBS
    service = (Path(a.__file__).parents[2] / "infra/runner/horizon-runners.service").read_text(encoding="utf-8")
    assert "EnvironmentFile=-%h/.config/horizon/ci-runner.conf" in service


# ------------------------------------------------------------------ only while the repository is private (issue #345)


@pytest.fixture
def admin_pc(monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]) -> dict[str, Any]:
    """An admin's PC with jobs waiting for every pool; the test sets the visibility and the containers."""
    world: dict[str, Any] = {"private": True, "states": {}, "runners": {}, "started": [], "on_a_job": set()}
    monkeypatch.setattr(a, "repo_role", lambda repo: "admin")
    monkeypatch.setattr(a, "repo_private", lambda repo: world["private"])
    monkeypatch.setattr(a, "queued_jobs", lambda repo: {"horizon-ci-ana": [0.0], "horizon-wsl": [0.0]})
    monkeypatch.setattr(a, "registered_runners", lambda repo: dict(world["runners"]))
    monkeypatch.setattr(a, "containers", lambda: dict(world["states"]))
    monkeypatch.setattr(a, "runs_a_job", lambda container: container in world["on_a_job"])
    monkeypatch.setattr(a, "resources", lambda: ROOMY)
    monkeypatch.setattr(a.Autoscaler, "start", lambda self, pool, *rest: world["started"].append(pool.label))
    return world


def test_a_public_repository_gets_no_runner(admin_pc: dict[str, Any], commands: list[list[str]]) -> None:
    admin_pc["private"] = False
    admin_pc["states"] = {
        "hz-Ana-ci-1-runner": "running",
        "hz-Ana-ci-1-dind": "running",
        "hz-Ana-wsl-1-runner": "running",
        "hz-bob-ci-1-runner": "running",
    }
    admin_pc["runners"] = {"hz-Ana-ci-1-runner": {**ONLINE, "id": 5}, "hz-Ana-wsl-1-runner": {**ONLINE, "id": 6}}
    admin_pc["on_a_job"] = {"hz-Ana-wsl-1-runner"}
    a.Autoscaler("o/r").step()
    assert admin_pc["started"] == []
    # No failover either: that would read and set the HORIZON_RUNNER variables. The running job finishes.
    assert commands == [
        ["gh", "api", "-X", "DELETE", "repos/o/r/actions/runners/5"],
        ["docker", "rm", "-f", "hz-Ana-ci-1-runner"],
        ["docker", "rm", "-f", "hz-Ana-ci-1-dind"],
    ]


def test_a_runner_that_has_just_taken_a_job_is_not_removed(
    admin_pc: dict[str, Any], commands: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_pc["private"] = False
    admin_pc["states"] = {"hz-Ana-ci-1-runner": "running"}
    admin_pc["runners"] = {"hz-Ana-ci-1-runner": {**ONLINE, "id": 5}}
    monkeypatch.setattr(a, "delete_runner", lambda repo, runner: False)
    a.Autoscaler("o/r").step()
    assert commands == []


def test_goes_on_when_the_repository_is_private_again(admin_pc: dict[str, Any]) -> None:
    scaler = a.Autoscaler("o/r")
    admin_pc["private"] = False
    scaler.step()
    assert admin_pc["started"] == []
    admin_pc["private"] = True
    scaler.step()
    assert "horizon-ci-Ana" in admin_pc["started"]


def test_unknown_visibility_starts_nothing(admin_pc: dict[str, Any], commands: list[list[str]]) -> None:
    admin_pc["states"] = {"hz-Ana-light-1-runner": "running"}
    scaler = a.Autoscaler("o/r")
    scaler.step()
    admin_pc["started"].clear()
    commands.clear()
    admin_pc["private"] = None
    scaler.step()
    assert admin_pc["started"] == [] and commands == []  # it was private: the waiting runner stays
    a.Autoscaler("o/r").step()  # never known: like public
    assert admin_pc["started"] == []
    assert commands == [["docker", "rm", "-f", "hz-Ana-light-1-runner"]]


def test_a_standing_by_service_still_updates(admin_pc: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    kept: list[float] = []
    monkeypatch.setattr(a.Autoscaler, "maintain", lambda self, runners, now: kept.append(now))
    admin_pc["private"] = False
    a.Autoscaler("o/r").step()
    assert len(kept) == 1


@pytest.mark.parametrize(
    ("code", "output", "expected"), [(0, "true\n", True), (0, "false\n", False), (0, "", None), (1, "", None)]
)
def test_reads_the_visibility(monkeypatch: pytest.MonkeyPatch, code: int, output: str, expected: bool | None) -> None:
    answer = a.subprocess.CompletedProcess([], code, output, "")
    monkeypatch.setattr(a.subprocess, "run", lambda *args, **kwargs: answer)
    assert a.repo_private("o/r") is expected
