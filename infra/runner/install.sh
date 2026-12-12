#!/usr/bin/env bash
# Install or update the self-hosted CI runners on this machine (docs/04-operations/self-hosted-runner.md).
# Run inside the WSL distribution that has Docker; needs `gh` logged in with admin rights on the repository.
#   infra/runner/install.sh
# Builds the runner image, copies the autoscaler to ~/horizon-runner and (re)starts its systemd user service.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"

command -v docker >/dev/null || { echo "docker not found: turn on Docker Desktop's WSL integration" >&2; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "gh is not logged in: run gh auth login" >&2; exit 1; }

docker build -q -t horizon-runner:latest "$here" >/dev/null
docker pull -q docker:29-dind >/dev/null
echo "image horizon-runner:latest built"

mkdir -p ~/horizon-runner ~/.config/systemd/user
install -m 0644 "$root/tools/runner/autoscale.py" ~/horizon-runner/autoscale.py
install -m 0644 "$here/horizon-runners.service" ~/.config/systemd/user/horizon-runners.service

# Linger: the user's services run from boot, not only while someone has a shell open.
loginctl show-user "$USER" -p Linger | grep -q yes || sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable horizon-runners.service >/dev/null 2>&1
systemctl --user restart horizon-runners.service
echo "horizon-runners.service running; logs: journalctl --user -u horizon-runners -f"
