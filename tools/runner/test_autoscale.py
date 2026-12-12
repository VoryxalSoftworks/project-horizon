"""The autoscaler's policy (issue #221): `decide()` and the container commands it runs."""

from __future__ import annotations

import autoscale as a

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
