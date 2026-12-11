# Self-hosted CI Runner

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-11 |
| **Related** | [AI contribution workflow](../03-engineering/ai-workflow.md) · [Work management](../03-engineering/work-management.md) · [`runner-ephemeral.sh`](../../infra/scripts/runner-ephemeral.sh) |

---

While the repository is private, GitHub-hosted runners use paid Actions minutes. Instead, every job can run on a self-hosted Linux runner in WSL2 on an operator's PC. One repository variable switches between the two:

| `HORIZON_RUNNER` | Where jobs run |
|---|---|
| unset | GitHub-hosted `ubuntu-latest` (and quickstart's Windows and macOS legs) |
| `horizon-wsl` | The self-hosted runner with that label. Quickstart runs only its Linux leg. |

Every step below is an operator action (AGENTS.md rule 6): registering a runner, setting the variable and making the registration token all need repository admin rights.

## 1. What runs on it, and the risk

Every job runs there, including CI, workbot, the roadmap jobs, AI review, deploy and infra. Deploy and infra jobs put the OCI API key and the GHCR pull token on the PC while they run. Anyone who can push a workflow to the repository can run code on the PC. That is acceptable only while the repository is private and limited to its members.

**Before making the repository public:** unset `HORIZON_RUNNER`, stop the runner and remove it under Settings → Actions → Runners. Public repositories get hosted minutes for free, and a self-hosted runner on a public repository runs code from strangers' pull requests.

## 2. Install, once

1. **WSL2 with Ubuntu 24.04.** In PowerShell, run `wsl --install -d Ubuntu-24.04`, then open Ubuntu and create a user.
2. **Docker.** In Docker Desktop, go to Settings → Resources → WSL integration and turn it on for Ubuntu. In Ubuntu, `docker run --rm hello-world` must work without `sudo`.
3. **Packages the jobs expect:** `sudo apt-get update && sudo apt-get install -y git curl jq unzip zstd build-essential`.
4. **GitHub CLI.** Install `gh` from <https://cli.github.com>, then run `gh auth login`. The account needs admin rights on the repository, because the script asks for runner registration tokens with it.
5. **The runner.** Download the latest Linux x64 runner into `~/actions-runner`. Take the version and checksum from the repository's Settings → Actions → Runners → New self-hosted runner page, and run only the download and extract commands it shows. Don't run its `config.sh` step: the script registers the runner itself.
6. **The script.** Copy `infra/scripts/runner-ephemeral.sh` from the repository into WSL, for example to `~/runner-ephemeral.sh`, and run `chmod +x` on it.

## 3. Run it

```bash
~/runner-ephemeral.sh VoryxalSoftworks/forecasting-saas-project horizon-wsl
```

The script loops. Each pass registers an ephemeral runner, runs one job and clears the job workspace, keeping only the tool cache. Stop it with Ctrl+C. Jobs only run while the script runs and the PC is awake. A queued job waits up to 24 hours for a runner, then fails.

CI binds the local stack's host ports: 5432, 6379, 7233, 8080, 8123, 8233, 9000, 9900 and 9901. Stop the local stack (`make down`) while the runner takes CI jobs, or the service containers can't start.

## 4. Switch

| Do | Where |
|---|---|
| Use the runner | Settings → Secrets and variables → Actions → Variables: set `HORIZON_RUNNER` to `horizon-wsl` |
| Back to hosted | Delete `HORIZON_RUNNER` |

The workflows read the variable when a run starts, so the switch changes no code. A test in `tools/tests/test_workflows.py` fails if a job hard-codes its runner.
