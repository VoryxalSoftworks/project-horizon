#!/usr/bin/env bash
# Remove the CI runner service, its containers and its image caches from this machine. A job it is running stops.
# `uv run --no-project tools/runner/enrol.py --remove` calls it, inside WSL2 on Windows. Safe to run again.
set -uo pipefail
systemctl --user disable --now horizon-runners.service 2>/dev/null
rm -f ~/.config/systemd/user/horizon-runners.service
rm -rf ~/horizon-runner
systemctl --user daemon-reload
if systemctl --user is-active --quiet horizon-runners.service; then echo "the service is still running"; exit 1; fi

docker ps -q >/dev/null 2>&1 || { echo "Docker does not answer, so its containers and caches are still there: start Docker"; exit 1; }
docker ps -aq --filter 'name=^hz-' | xargs -r docker rm -f >/dev/null || { echo "some hz-* containers are still there"; exit 1; }
docker volume ls -q --filter 'name=^hz-' | xargs -r docker volume rm >/dev/null || { echo "some hz-* volumes are still there"; exit 1; }
docker image rm horizon-runner:latest >/dev/null 2>&1 || true
