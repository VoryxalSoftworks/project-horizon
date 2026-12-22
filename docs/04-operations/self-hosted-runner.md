# Self-hosted CI Runners

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-21 |
| **Related** | [AI contribution workflow](../03-engineering/ai-workflow.md) · [Work management](../03-engineering/work-management.md) · [`autoscale.py`](../../tools/runner/autoscale.py) · [`infra/runner/`](../../infra/runner/) |

---

Each contributor's PC runs the checks of the pull requests that contributor opens. The same service on a repository admin's PC also runs the shared jobs and covers for contributors whose PC is off.

**The repository's visibility decides, and nobody switches anything** (issue #345):

| Repository | Jobs run on |
|---|---|
| Public | GitHub's own runners, which are free for public repositories. No PC runs a job, whatever the variables below say |
| Private | The contributors' PCs, as the rest of this page describes, or GitHub's runners alone ([below](#private-without-any-pc)) |

Each run reads the visibility from the event that started it. The service on a PC also asks GitHub on every pass: while the repository is public, or GitHub does not say, it starts no runner, and while it is public it removes its waiting ones and does not fail over. A job that is already running finishes. The service stays installed and goes on when the repository is private again.

**After a change of visibility, push again instead of re-running an old run.** A re-run keeps the event, and so the choice, of the first attempt. A run from the private time waits for a PC that does not come while the repository is public: cancel it.

While the repository is private:

| Job | Runs on |
|---|---|
| `ci` and `quickstart` on a pull request | The author's PC, label `horizon-ci-<login>`. After 10 minutes without an answer from it, an admin's PC |
| The same for a fork, a bot or someone else's push to the author's branch; `ci` on `main`, deploy, infra | `HORIZON_RUNNER` (below) |
| Workbot, its sweep, the roadmap report, AI review, merge-when-ready | `HORIZON_RUNNER_LIGHT` (below) |

**A contributor's AI agent sets this up** when it claims an issue or opens a pull request ([§2](#2-install)). To switch the whole arrangement off, set the variable `HORIZON_PR_RUNNERS` to `shared`: pull requests then follow `HORIZON_RUNNER` like every other job.

While the repository is private, the shared jobs run on GitHub-hosted runners first. The admins' PCs are the fallback, for when hosted runners are unavailable: the Actions spending limit is reached, payments fail, or hosted jobs wait in the queue. Two repository variables say where shared jobs go:

| Variable | Unset (the normal state) | Set (fallback) |
|---|---|---|
| `HORIZON_RUNNER` | Shared CI, deploy and infra jobs on GitHub-hosted `ubuntu-latest` (quickstart also on Windows and macOS) | Those jobs on the self-hosted pool `horizon-wsl`. Quickstart runs only its Linux leg. |
| `HORIZON_RUNNER_LIGHT` | Workbot, the workbot sweep, the roadmap report, AI review and merge-when-ready follow `HORIZON_RUNNER` | Those jobs on the light pool, `horizon-wsl-light` |

**Failover is automatic, switching back is not.** Every 2 minutes the autoscaler on an admin's PC looks at the last 30 minutes of runs. If GitHub refused to start a hosted job (the job failed with no runner and the annotation "The job was not started because…") or a hosted job has waited in the queue for 15 minutes, it sets both variables to the local labels and re-runs what could not start: the failed jobs of a refused run, or the whole of a stuck run, which it cancels first. Once hosted runners work again (a new billing month, a raised spending limit), the operator deletes both variables. While they are unset, the local pools only finish jobs already labelled for them and keep no runner warm.

### Private, without any PC

A private repository can stay on GitHub's own runners, within the plan's included minutes ([what the checks cost](../03-engineering/development-workflow.md#what-the-checks-cost)). An admin sets this once:

1. Set the repository variable `HORIZON_PR_RUNNERS` to `shared`, and delete `HORIZON_RUNNER` and `HORIZON_RUNNER_LIGHT`.
2. On every enrolled PC, remove the service (`enrol.py --remove`, [§3](#3-operate)). An admin's service that stays would fail over: it sets those variables again as soon as GitHub refuses a job.

When the included minutes run out, GitHub starts no job until the month ends or a budget allows more. Nothing breaks: checks do not start, so pull requests wait to merge. Whoever cannot wait runs `tools/check.py` and the integration tests on their own PC to know whether a change is sound, but the merge still waits for the checks.

The runners register with the PC owner's own `gh` login; there is no shared token. The login needs the right to manage the repository's runners: admins have it, and [§4](#4-operator-set-up-once) gives it to everyone else. Until then, an admin's PC runs their checks.

## 1. How it works

```mermaid
flowchart LR
    GH["GitHub: queued jobs"] -->|polled every 15 s| AS["autoscale.py on one PC<br/>(systemd user service)"]
    AS -->|"one just-in-time runner per job"| S1
    AS --> S2
    AS --> L1
    subgraph S1["slot ci-1: the owner's checks"]
        R1["runner container"] -->|"shares network and socket"| D1["Docker-in-Docker daemon<br/>(image cache kept)"]
    end
    subgraph S2["slot wsl-1: shared jobs, admins only"]
        R2["runner container"] --> D2["Docker-in-Docker daemon"]
    end
    subgraph L1["slot light-1: short shared jobs, admins only"]
        R3["runner container, no Docker"]
    end
```

- **Slots.** A slot of a Docker pool is two containers: a Docker-in-Docker daemon and a runner joined to its network. A job's service containers and its kind cluster start in the slot's own daemon and answer on `localhost`, as on a hosted runner, so two jobs never clash on ports. The work folder is mounted at the same path in both, so `docker run -v "$PWD:/repo"` works. A light slot is the runner alone, without Docker.
- **Runners.** Each runner is just-in-time: GitHub issues a one-time configuration for one job, the runner takes it and exits, and the autoscaler removes the container and empties the work folder (the tool cache stays). Nothing a job leaves behind reaches the next one, except the slot's image cache.
- **Scaling.** Every 15 seconds (less often while many runs are open, to stay within GitHub's API limit) the autoscaler counts the queued jobs for each label and starts a runner for each job no idle runner is waiting for. It stays within the pool's maximum, runs at most two Docker jobs at once on the PC, starts a Docker job only if 1.5 GB of memory is available, and starts none while the load average is above 1.25 per CPU, except that a pool with work and no runner always gets one. Idle runners are retired after 5 minutes and idle daemons stopped after 15. Their volumes stay, so the next job finds its images cached.

| Pool | Label | Served by | Maximum | Kept warm | Docker |
|---|---|---|---|---|---|
| Own checks | `horizon-ci-<login>` | Its owner's PC | 2 | 0 | yes |
| Shared CI, deploy, infra | `horizon-wsl` | Every admin's PC | 2 | 0 | yes |
| Workbot, roadmap, AI review, merge | `horizon-wsl-light` | Every admin's PC | 2 | 1 while the variables are set | no |
| Rescue | The absent author's label | Every admin's PC | 1 | 0 | yes |

The limits are in `pools_for`, `SHARED_POOLS` and `MAX_DOCKER_JOBS` in [`autoscale.py`](../../tools/runner/autoscale.py). Raise them only with the processors and memory to match (§3): on a 4-core PC, three CI jobs at once saturated the CPU until WSL stopped answering. If jobs on a slower PC hit their time limits, let it run one Docker job at a time: in WSL, put `HORIZON_RUNNER_DOCKER_JOBS=1` in `~/.config/horizon/ci-runner.conf` and run `systemctl --user restart horizon-runners`. Updates keep the file. When two admins' PCs start a runner for the same shared job, the spare one is retired by the idle timeout.

- **Rescue.** When a contributor's job has waited 10 minutes and none of that person's runners has been online for the last 2, an admin's PC runs it, one job at a time. This also covers people who never installed the service. With no admin's PC on either, the job waits until one is, and GitHub cancels it after 24 hours.
- **Updates.** Every hour the service compares `infra/runner/` and `tools/runner/` on `main` with what it installed, and reinstalls itself when no job is running. Whatever merges there therefore runs on every enrolled PC.
- **Leaving.** When the owner has had no write access for three checks in a row (20 to 30 minutes), the service lets a running job finish, deletes its containers and volumes, and disables itself. If access comes back, the person's agent installs it again at their next claim. Admins' PCs delete the registrations a departed person's PC left behind.

### The risk

- **Your own checks run code from your pull requests on your PC**, dependencies included. The Docker-in-Docker daemon is privileged, so a hostile dependency can get out of the container and reach the PC, the GitHub login stored in WSL included.
- **Other people's code stays off a contributor's PC.** The label does not ensure that, because anyone who can push a branch can edit `runs-on`. Before a job's containers and steps start, [`job_guard.py`](../../infra/runner/job_guard.py) reads the event GitHub sent and kills the job unless the PC's owner opened the pull request from a branch of this repository and made the push. Commits by others that the owner then pushes on top of do run there.
- **An admin's PC runs everything else:** other contributors' checks while their PC is off, someone else's pushes to a pull request, and deploy and infra jobs, which put the OCI API key and the GHCR pull token there while they run. The merge App's key passes through the light pool. Rescued jobs of different authors share one image cache.

That is acceptable only while the repository is private and limited to its members.

**While the repository is public, no PC takes jobs**, because anyone can open a pull request, and a pull request can edit `runs-on`. Three things hold independently: the workflows ask for GitHub's runners, the service starts none, and the job guard kills any job whose event says the repository is public.

**Before making the repository public**, check that:

1. every PC that was ever enrolled, switched off or not, has a service from 2026-12-22 or later: `grep -c may_run_jobs ~/horizon-runner/autoscale.py` in its Ubuntu prints 2 or more. An older one runs strangers' code as soon as the PC is on, and updates itself only after an hour. If you cannot check a PC, have its owner run `enrol.py --remove` first, or wait;
2. Settings → Actions → General asks for approval of workflow runs from **all external contributors**. GitHub's default asks only for a person's first contribution;
3. no runner is left under Settings → Actions → Runners that this service did not create;
4. the code, the history, the issues and the logs of past runs may be read by anyone. Making the repository private again does not take copies back.

## 2. Install

**Nobody has to do this by hand.** After a `/claim` or `gh pr create`, a Claude Code hook ([`.claude/settings.json`](../../.claude/settings.json)) reminds the agent when this PC has no running runner; [AGENTS.md](../../AGENTS.md) gives other agents the same rule. The hook changes nothing. The agent then runs, under the person's own permission settings:

```bash
uv run --no-project tools/runner/enrol.py --auto
```

It asks nothing, does only what is missing, and does nothing when the runner is up:

1. **Linux.** On Windows it works inside WSL2's default distribution, which must be Ubuntu or Debian.
2. **GitHub CLI.** It installs `gh` in Ubuntu if it is missing or too old, and signs it in with the login the person already uses on Windows. The login goes from one `gh` to the other and is never shown to the agent or logged. In Ubuntu it is stored as `gh auth login` stores it: in a file only that user can read. If this login may not register runners yet (§4), it stops here, and a later claim tries again.
3. **Docker.** It starts the Docker this PC has, Docker Desktop or Docker Engine. It installs Docker Engine in Ubuntu only where there is none, and never replaces one.
4. **Service.** `infra/runner/install.sh` builds the runner image (GitHub's runner image plus make, build tools, zstd, pipx, kubectl, the Docker compose plugin, the AWS CLI and the job guard) and starts `horizon-runners.service`, which updates itself from then on.
5. **Restart.** Linger starts the service with Linux. On Windows, the scheduled task "Horizon CI runner" starts Docker Desktop, or Ubuntu if the runner uses the Docker Engine there, when the person signs in.

It ends with a notice for the person: what now runs on their PC, the risk, and how to remove it.

**What only a person can do** comes back as one line that starts with `NEEDS YOU`, and the claim or pull request goes on meanwhile:

| Missing | Step |
|---|---|
| WSL2 | PowerShell as administrator: `wsl --install -d Ubuntu`, restart, choose a Linux user name |
| systemd in an old WSL distribution | `wsl --shutdown` after the agent turned it on (it closes everything open in WSL) |
| A GitHub login on the PC | `wsl gh auth login` (`gh auth login` on Linux) |
| A Docker that does not start, or that this user may not use | What it prints: start it, or join the `docker` group |
| WSL integration in Docker Desktop | Settings → Resources → WSL integration, on for Ubuntu |
| Docker, `gh` or linger on a Linux where `sudo` asks for a password | The `sudo …` line it prints |

**Opting out.** `enrol.py --remove` removes the service and is remembered: no agent installs it again unless the person asks (`--auto --again`). A "no" to `make setup`, which asks before installing, counts the same. macOS is not supported. In all these cases an admin's PC runs the person's checks.

## 3. Operate

| Do | Command, inside Ubuntu |
|---|---|
| Follow what it does | `journalctl --user -u horizon-runners -f` |
| See the slots | `docker ps --filter name=^hz-` |
| Restart | `systemctl --user restart horizon-runners` |
| Stop, keeping the image caches (delete the containers) | `systemctl --user stop horizon-runners`, then `docker rm -f $(docker ps -aq --filter name=^hz-)` |
| Free the image caches (delete the volumes) | `docker volume rm $(docker volume ls -q --filter name=^hz-)` |
| Use GitHub's runners or the PCs | Nothing to run: it follows the repository's visibility |
| Back to hosted runners after a failover (private repository) | An admin deletes `HORIZON_RUNNER` and `HORIZON_RUNNER_LIGHT` |
| Test a change to the runner before it merges | `HORIZON_RUNNER_PIN=1 infra/runner/install.sh` (no self-update); without the variable, back to `main` within an hour |
| Remove it from the PC, for good | `uv run --no-project tools/runner/enrol.py --remove`, from the clone on Windows or Linux. A running job stops |
| See whether it failed over | `gh variable list`, or `journalctl --user -u horizon-runners \| grep switching` |

**A job fails at once and shows no log.** The guard refused it: the job asked for one contributor's label from another person's pull request or push, or the repository is public. Check for an edited `runs-on`.

**No runner starts.** `journalctl --user -u horizon-runners | grep -E "public|private"` shows whether the service stands by because the repository is public.

**Keeping it up.** Jobs run only while Docker Desktop and WSL are up and the PC is awake; otherwise an admin's PC takes your checks. Docker Desktop starting at sign-in starts the WSL distribution, and with it the service. Set the Windows power plan so the PC doesn't sleep while plugged in.

**Memory.** A slot running the integration job holds PostgreSQL, ClickHouse, Valkey, MinIO, Temporal and Keycloak, and the preview job adds a kind cluster: plan on 3 to 4 GB for such a job. WSL gets half the PC's memory by default; to give it more, set it in `%UserProfile%\.wslconfig` and run `wsl --shutdown`:

```ini
[wsl2]
memory=8GB
processors=4
```

The local stack (`make up`) no longer clashes with CI: CI's containers live inside the slots' own daemons.

## 4. Operator set-up (once)

Humans only (AGENTS.md rule 6), in this order:

1. **Let non-admins register runners.** Organization settings → Repository roles → create a role that inherits *Maintain* (or *Write*) and adds *Manage repository Actions runners*. Give that role on this repository to the teams that already have write access, so new members need nothing more. Admins need nothing. GitHub's documentation does not say that this permission covers one-job runner configurations, so check it with a non-admin login first; it must print a number, and the runner it creates disappears on its own:

   ```bash
   gh api -X POST repos/VoryxalSoftworks/project-horizon/actions/runners/generate-jitconfig \
     -f name=permission-check -F runner_group_id=1 -f 'labels[]=permission-check' --jq .runner.id
   ```

   If it answers 403, that person's PC cannot register runners, and an admin's PC runs their checks.
2. **Update the PCs that ran the service before 2026-12-21** (before runner names carried their owner's login): run `infra/runner/install.sh` once more there. It removes the old containers. Their image caches stay until `docker volume rm $(docker volume ls -q --filter name=^hz-horizon-wsl)`.

Keep the service running on at least one admin's PC: it runs the checks of everyone who has no runner yet. New contributors need only the team membership of step 1; their agent does the rest.
