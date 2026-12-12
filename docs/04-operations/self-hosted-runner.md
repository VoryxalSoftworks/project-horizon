# Self-hosted CI Runners

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-12 |
| **Related** | [AI contribution workflow](../03-engineering/ai-workflow.md) · [Work management](../03-engineering/work-management.md) · [`autoscale.py`](../../tools/runner/autoscale.py) · [`infra/runner/`](../../infra/runner/) |

---

Jobs run on GitHub-hosted runners first. Self-hosted runners in WSL2 on an operator's PC are the fallback, for when hosted runners are unavailable: the Actions spending limit is reached, payments fail, or hosted jobs wait in the queue. Two repository variables say where jobs go:

| Variable | Unset (the normal state) | Set (fallback) |
|---|---|---|
| `HORIZON_RUNNER` | CI, deploy and infra jobs on GitHub-hosted `ubuntu-latest` (quickstart also on Windows and macOS) | Those jobs on the self-hosted pool `horizon-wsl`. Quickstart runs only its Linux leg. |
| `HORIZON_RUNNER_LIGHT` | Workbot, the workbot sweep, the roadmap report, AI review and merge-when-ready follow `HORIZON_RUNNER` | Those jobs on the light pool, `horizon-wsl-light` |

**Failover is automatic, switching back is not.** Every 2 minutes the autoscaler looks at the last 30 minutes of runs. If GitHub refused to start a hosted job (the job failed with no runner and the annotation "The job was not started because…") or a hosted job has waited in the queue for 15 minutes, it sets both variables to the local labels and re-runs what could not start: the failed jobs of a refused run, or the whole of a stuck run, which it cancels first. Once hosted runners work again (a new billing month, a raised spending limit), the operator deletes both variables. While they are unset, the local pools only finish jobs already labelled for them and keep no runner warm.

Every step below is an operator action (AGENTS.md rule 6): the runners register with the operator's `gh` login, which needs repository admin rights.

## 1. How it works

```mermaid
flowchart LR
    GH["GitHub: queued jobs"] -->|polled every 15 s| AS["autoscale.py<br/>(systemd user service)"]
    AS -->|"one just-in-time runner per job"| S1
    AS --> S2
    AS --> L1
    subgraph S1["slot horizon-wsl-1"]
        R1["runner container"] -->|"shares network and socket"| D1["Docker-in-Docker daemon<br/>(image cache kept)"]
    end
    subgraph S2["slot horizon-wsl-2"]
        R2["runner container"] --> D2["Docker-in-Docker daemon"]
    end
    subgraph L1["slot horizon-wsl-light-1"]
        R3["runner container, no Docker"]
    end
```

- **Slots.** A slot of the `horizon-wsl` pool is two containers: a Docker-in-Docker daemon and a runner joined to its network. A job's service containers and its kind cluster start in the slot's own daemon and answer on `localhost`, as on a hosted runner, so two jobs never clash on ports. The work folder is mounted at the same path in both, so `docker run -v "$PWD:/repo"` works. A light slot is the runner alone, without Docker.
- **Runners.** Each runner is just-in-time: GitHub issues a one-time configuration for one job, the runner takes it and exits, and the autoscaler removes the container and empties the work folder (the tool cache stays). Nothing a job leaves behind reaches the next one, except the slot's image cache.
- **Scaling.** Every 15 seconds the autoscaler counts the queued jobs for each label and starts a runner for each job no idle runner is waiting for. It stays within the pool's maximum, starts a `horizon-wsl` job only if 1.5 GB of memory is available, and starts none while the load average is above 1.25 per CPU, except that a pool with work and no runner always gets one. Idle runners are retired after 5 minutes and idle daemons stopped after 15. Their volumes stay, so the next job finds its images cached.

| Pool | Label | Maximum | Kept warm | Docker |
|---|---|---|---|---|
| CI, deploy, infra | `horizon-wsl` | 2 | 0 | yes |
| Workbot, roadmap, AI review | `horizon-wsl-light` | 2 | 1 | no |

The limits are in `POOLS` in [`autoscale.py`](../../tools/runner/autoscale.py). Raise the maximum only with the processors and memory to match (§3): on a 4-core PC, three CI jobs at once saturated the CPU until WSL stopped answering.

### The risk

Every job runs on the PC, including deploy and infra jobs, which put the OCI API key and the GHCR pull token there while they run. Docker-in-Docker daemons run privileged. Anyone who can push a workflow to the repository can run code on the PC. That is acceptable only while the repository is private and limited to its members.

**Before making the repository public:** unset both variables, run `systemctl --user disable --now horizon-runners` and remove any runner left under Settings → Actions → Runners. A self-hosted runner on a public repository runs code from strangers' pull requests.

## 2. Install

1. **WSL2 with Ubuntu** and systemd (the default on current Ubuntu: `/etc/wsl.conf` has `systemd=true` under `[boot]`).
2. **Docker Desktop** with Settings → Resources → WSL integration turned on for that distribution, and "Start Docker Desktop when you sign in" on. In Ubuntu, `docker run --rm hello-world` must work without `sudo`.
3. **GitHub CLI.** Install `gh` from <https://cli.github.com> and run `gh auth login` with an account that has admin rights on the repository.
4. **Install.** From a clone of the repository, inside Ubuntu:

   ```bash
   infra/runner/install.sh
   ```

   It builds the runner image (`infra/runner/Dockerfile`: GitHub's runner image plus make, build tools, zstd, pipx, kubectl and the AWS CLI), copies the autoscaler to `~/horizon-runner`, turns on linger so the service runs without an open shell (it asks for `sudo` once), and starts `horizon-runners.service`. Run it again after changing anything in `infra/runner/` or `tools/runner/`.
5. **Leave the variables unset.** The autoscaler sets them when it fails over (§1). To use the local runners on purpose, set `HORIZON_RUNNER` to `horizon-wsl` and `HORIZON_RUNNER_LIGHT` to `horizon-wsl-light` under Settings → Secrets and variables → Actions → Variables.

## 3. Operate

| Do | Command, inside Ubuntu |
|---|---|
| Follow what it does | `journalctl --user -u horizon-runners -f` |
| See the slots | `docker ps --filter name=^hz-` |
| Restart | `systemctl --user restart horizon-runners` |
| Stop, keeping the image caches | `systemctl --user stop horizon-runners`, then `docker rm -f $(docker ps -aq --filter name=^hz-)` |
| Free the image caches | `docker volume rm $(docker volume ls -q --filter name=^hz-)` |
| Back to hosted runners after a failover | Delete both variables |
| See whether it failed over | `gh variable list`, or `journalctl --user -u horizon-runners \| grep switching` |

**Keeping it up.** Jobs run only while Docker Desktop and WSL are up and the PC is awake; a queued job waits up to 24 hours, then fails. Docker Desktop starting at sign-in starts the WSL distribution, and with it the service. Set the Windows power plan so the PC doesn't sleep while plugged in.

**Memory.** A slot running the integration job holds PostgreSQL, ClickHouse, Valkey, MinIO, Temporal and Keycloak, and the preview job adds a kind cluster: plan on 3 to 4 GB for such a job. WSL gets half the PC's memory by default; to give it more, set it in `%UserProfile%\.wslconfig` and run `wsl --shutdown`:

```ini
[wsl2]
memory=8GB
processors=4
```

The local stack (`make up`) no longer clashes with CI: CI's containers live inside the slots' own daemons.
