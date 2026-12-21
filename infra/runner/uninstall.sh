#!/usr/bin/env bash
# Remove the CI runner service, its containers and its image caches from this machine. A job it is running stops.
# `uv run --no-project tools/runner/enrol.py --remove` calls it, inside WSL2 on Windows.
set -uo pipefail
systemctl --user disable --now horizon-runners.service 2>/dev/null
if docker info >/dev/null 2>&1; then
  docker ps -aq --filter 'name=^hz-' | xargs -r docker rm -f >/dev/null
  docker volume ls -q --filter 'name=^hz-' | xargs -r docker volume rm >/dev/null
  docker image rm horizon-runner:latest >/dev/null 2>&1
fi
rm -f ~/.config/systemd/user/horizon-runners.service
rm -rf ~/horizon-runner
systemctl --user daemon-reload
! systemctl --user is-active --quiet horizon-runners.service
