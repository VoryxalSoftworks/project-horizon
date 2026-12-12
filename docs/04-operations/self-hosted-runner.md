# Self-hosted CI Runner

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-12 |
| **Related** | [AI contribution workflow](../03-engineering/ai-workflow.md) · [Work management](../03-engineering/work-management.md) · [`runner-ephemeral.sh`](../../infra/scripts/runner-ephemeral.sh) |

---

While the repository is private, GitHub-hosted runners use paid Actions minutes. Instead, every job can run on a self-hosted Linux runner in WSL2 on an operator's PC. One repository variable switches between the two:

| `HORIZON_RUNNER` | Where jobs run |
|---|---|
| unset | GitHub-hosted `ubuntu-latest` (and quickstart's Windows and macOS legs) |
| `horizon-wsl` | The self-hosted runner with that label. Quickstart runs only its Linux leg. |

Three kinds of runner share the work, since each takes one job at a time:

| Runner | Variable | Takes |
|---|---|---|
| Main (`horizon-wsl`), one instance | `HORIZON_RUNNER` | The jobs that bind fixed host ports: CI's `migrations`, `integration` and `preview`, and quickstart. Two of them at once would clash, so they run one after the other. |
| Pool (`horizon-wsl-pool`), two instances | `HORIZON_RUNNER_POOL`, then `HORIZON_RUNNER` | Every other CI and deploy job: `backend`, `web`, `docs`, `infra`, `secrets`, `workbot`, and deploy's `plan`, `build` and environment jobs. They bind no host ports, so they run in parallel. |
| Light (`horizon-wsl-light`), one instance | `HORIZON_RUNNER_LIGHT`, then `HORIZON_RUNNER` | Workbot, the workbot sweep, the roadmap progress report and AI review, so a `/claim` never waits behind CI. |

With one runner, a CI run took 41 minutes, of which 14 were jobs running; the rest was waiting behind jobs from other runs. A test in `tools/tests/test_workflows.py` fails if a pool job binds host ports.

Every step below is an operator action (AGENTS.md rule 6): registering a runner, setting the variable and making the registration token all need repository admin rights.

## 1. What runs on it, and the risk

Every job runs there, including CI, workbot, the roadmap jobs, AI review, deploy and infra. Deploy and infra jobs put the OCI API key and the GHCR pull token on the PC while they run. Anyone who can push a workflow to the repository can run code on the PC. That is acceptable only while the repository is private and limited to its members.

**Before making the repository public:** unset `HORIZON_RUNNER`, `HORIZON_RUNNER_POOL` and `HORIZON_RUNNER_LIGHT`, stop every runner and remove them under Settings → Actions → Runners. Public repositories get hosted minutes for free, and a self-hosted runner on a public repository runs code from strangers' pull requests.

## 2. Install, once

1. **WSL2 with Ubuntu 24.04.** In PowerShell, run `wsl --install -d Ubuntu-24.04`, then open Ubuntu and create a user.
2. **Docker.** In Docker Desktop, go to Settings → Resources → WSL integration and turn it on for Ubuntu. In Ubuntu, `docker run --rm hello-world` must work without `sudo`.
3. **Tools the jobs expect.** GitHub-hosted images ship these, and a bare Ubuntu doesn't. The `setup-*` actions and `helm/kind-action` install the rest (Python, uv, Node, pnpm, Terraform, Helm, kind).

   ```bash
   sudo apt-get update && sudo apt-get install -y git curl jq unzip zstd build-essential pipx
   # AWS CLI v2 (deploy and infra jobs)
   curl -fsSL https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip -o /tmp/awscliv2.zip
   unzip -q /tmp/awscliv2.zip -d /tmp && sudo /tmp/aws/install
   # kubectl (deploy jobs)
   curl -fsSLO "https://dl.k8s.io/release/$(curl -fsSL https://dl.k8s.io/release/stable.txt)/bin/linux/amd64/kubectl"
   sudo install -m 0755 kubectl /usr/local/bin/kubectl && rm kubectl
   ```

   The `oci-login` action installs the OCI CLI with `pipx` on first use.
4. **GitHub CLI.** Install `gh` from <https://cli.github.com>, then run `gh auth login`. The account needs admin rights on the repository, because the script asks for runner registration tokens with it.
5. **The runner.** Download the latest Linux x64 runner into `~/actions-runner`. Take the version and checksum from the repository's Settings → Actions → Runners → New self-hosted runner page, and run only the download and extract commands it shows. Don't run its `config.sh` step: the script registers the runner itself.
6. **The script.** Copy `infra/scripts/runner-ephemeral.sh` from the repository into WSL, for example to `~/runner-ephemeral.sh`, and run `chmod +x` on it.

## 3. Run it

```bash
~/runner-ephemeral.sh VoryxalSoftworks/forecasting-saas-project horizon-wsl
```

Then the light runner, in a second terminal. It needs its own copy of the runner: extract the same download again into `~/actions-runner-light`.

```bash
RUNNER_DIR=~/actions-runner-light ~/runner-ephemeral.sh VoryxalSoftworks/forecasting-saas-project horizon-wsl-light
```

Then the pool: two more copies of the runner, in `~/actions-runner-pool-1` and `~/actions-runner-pool-2`, each started in its own terminal with its own name.

```bash
RUNNER_DIR=~/actions-runner-pool-1 RUNNER_NAME=horizon-wsl-pool-1 ~/runner-ephemeral.sh VoryxalSoftworks/forecasting-saas-project horizon-wsl-pool
RUNNER_DIR=~/actions-runner-pool-2 RUNNER_NAME=horizon-wsl-pool-2 ~/runner-ephemeral.sh VoryxalSoftworks/forecasting-saas-project horizon-wsl-pool
```

Start them all inside the Ubuntu distribution that has Docker's WSL integration turned on. The script loops. Each pass registers an ephemeral runner, runs one job and clears the job workspace, keeping only the tool cache. Stop it with Ctrl+C, which also removes the idle runner from GitHub.

**Keep it running.** Jobs only run while the script runs, WSL is up and the PC is awake. A queued job waits up to 24 hours for a runner, then fails.
- Set the Windows power plan so the PC doesn't sleep while plugged in.
- To start the runners at sign-in, create a Task Scheduler task for each one, the pool instances included. One runs `wsl.exe -d Ubuntu-24.04 -- ~/runner-ephemeral.sh VoryxalSoftworks/forecasting-saas-project horizon-wsl`. The other runs `wsl.exe -d Ubuntu-24.04 -- env RUNNER_DIR=/home/<user>/actions-runner-light ~/runner-ephemeral.sh VoryxalSoftworks/forecasting-saas-project horizon-wsl-light`.

**Resources.** The integration job runs PostgreSQL, ClickHouse, Valkey, MinIO, Temporal and Keycloak together, and the preview job adds a kind cluster. Give WSL at least 8 GB of memory and 4 processors in `%UserProfile%\.wslconfig`:

```ini
[wsl2]
memory=8GB
processors=4
```

Then run `wsl --shutdown` and start Ubuntu again.

CI binds the local stack's host ports: 5432, 6379, 7233, 8080, 8123, 8233, 9000, 9900 and 9901. Stop the local stack (`make down`) while the runner takes CI jobs, or the service containers can't start.

## 4. Switch

| Do | Where |
|---|---|
| Use the runners | Settings → Secrets and variables → Actions → Variables: set `HORIZON_RUNNER` to `horizon-wsl`, `HORIZON_RUNNER_POOL` to `horizon-wsl-pool` and `HORIZON_RUNNER_LIGHT` to `horizon-wsl-light` |
| Back to hosted | Delete the three variables |

The workflows read the variable when a run starts, so the switch changes no code. A test in `tools/tests/test_workflows.py` fails if a job hard-codes its runner.
