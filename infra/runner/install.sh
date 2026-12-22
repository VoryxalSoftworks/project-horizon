#!/usr/bin/env bash
# Install or update the self-hosted CI runners on this machine (docs/04-operations/self-hosted-runner.md).
# tools/runner/enrol.py runs it (for an AI agent, or `make setup` after asking), and the service itself when `main` has a newer version.
# By hand: inside the WSL distribution that has Docker, with `gh` logged in.
#   infra/runner/install.sh
#   HORIZON_RUNNER_PIN=1 infra/runner/install.sh   # keep this version: no self-update, to test a change
# Builds the runner image, copies the autoscaler to ~/horizon-runner and (re)starts its systemd user service.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"

command -v docker >/dev/null || { echo "docker not found: turn on Docker Desktop's WSL integration" >&2; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "gh is not logged in: run gh auth login" >&2; exit 1; }

# Only public images, so without the person's Docker login: Docker Desktop keeps it behind a Windows program, and when
# WSL cannot start that one, every pull fails.
DOCKER_HOST="${DOCKER_HOST:-$(docker context inspect --format '{{.Endpoints.docker.Host}}')}"
export DOCKER_HOST
anonymous="$(mktemp -d)"
trap 'rm -rf "$anonymous"' EXIT
DOCKER_CONFIG="$anonymous" docker build -q -t horizon-runner:latest "$here" >/dev/null
DOCKER_CONFIG="$anonymous" docker pull -q docker:29-dind >/dev/null
echo "image horizon-runner:latest built"

mkdir -p ~/horizon-runner ~/.config/systemd/user
install -m 0644 "$root/tools/runner/autoscale.py" ~/horizon-runner/autoscale.py
if [ -n "${HORIZON_RUNNER_PIN:-}" ]; then touch ~/horizon-runner/pinned; else rm -f ~/horizon-runner/pinned; fi
install -m 0644 "$here/horizon-runners.service" ~/.config/systemd/user/horizon-runners.service

# Linger: the user's services run from boot, not only while someone has a shell open.
loginctl show-user "$USER" -p Linger | grep -q yes || sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
# A service from before #331 would go on creating containers meanwhile. During a self-update this script runs inside the
# service, so it must not stop it.
[ -n "${HORIZON_RUNNER_VERSION:-}" ] || systemctl --user stop horizon-runners.service 2>/dev/null || true
# Containers from before runner names carried their owner's login (#331): nothing manages them any more.
docker ps -aq --filter 'name=^hz-horizon-wsl' | xargs -r docker rm -f >/dev/null
systemctl --user enable horizon-runners.service >/dev/null 2>&1
echo "horizon-runners.service starting; logs: journalctl --user -u horizon-runners -f"
# What is installed: the autoscaler updates itself when `main` differs. A checkout's version is unknown, so it is empty.
printf '%s\n' "${HORIZON_RUNNER_VERSION:-}" > ~/horizon-runner/version
# Last, and without waiting: during a self-update this script runs inside the service it restarts.
systemctl --user restart --no-block horizon-runners.service
