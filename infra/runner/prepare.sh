#!/usr/bin/env bash
# Install what the CI runner needs and this Linux lacks (docs/04-operations/self-hosted-runner.md). Runs as root;
# tools/runner/enrol.py calls it, inside WSL2 on Windows, with only the parts that are missing.
#   sudo bash infra/runner/prepare.sh <user> [docker] [gh] [systemd]
set -euo pipefail
user="${1:?usage: prepare.sh <user> [docker] [gh] [systemd]}"
shift
id "$user" >/dev/null
export DEBIAN_FRONTEND=noninteractive

for part in "$@"; do
  case "$part" in
    systemd)
      # WSL only: it takes effect after `wsl --shutdown`.
      touch /etc/wsl.conf
      sed -i '/^[[:space:]]*systemd[[:space:]]*=/d' /etc/wsl.conf
      if grep -q '^\[boot\]' /etc/wsl.conf; then sed -i '/^\[boot\]/a systemd=true' /etc/wsl.conf
      else printf '\n[boot]\nsystemd=true\n' >> /etc/wsl.conf; fi
      ;;
    gh)
      # GitHub's own package source: Ubuntu 22.04's package is too old for the autoscaler.
      apt-get update -q && apt-get install -yq curl ca-certificates
      install -d -m 0755 /etc/apt/keyrings
      curl -fsSLo /etc/apt/keyrings/githubcli-archive-keyring.gpg https://cli.github.com/packages/githubcli-archive-keyring.gpg
      chmod 0644 /etc/apt/keyrings/githubcli-archive-keyring.gpg
      echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list
      apt-get update -q && apt-get install -yq gh
      ;;
    docker)
      # enrol.py asks for this only where no Docker exists; --no-remove is the second guard.
      # The socket belongs to the user, not only to the `docker` group: sessions already open, the user's systemd
      # among them, would not see a new group. Both give the same rights.
      install -d -m 0755 /etc/systemd/system/docker.socket.d
      printf '[Socket]\nSocketUser=%s\n' "$user" > /etc/systemd/system/docker.socket.d/horizon-runner.conf
      systemctl daemon-reload
      apt-get update -q && apt-get install -yq --no-remove docker.io
      systemctl enable docker.socket docker.service
      systemctl restart docker.socket docker.service
      ;;
    *) echo "unknown part: $part" >&2; exit 2 ;;
  esac
done

# The user's services run from boot, not only while someone has a shell open.
if command -v loginctl >/dev/null; then loginctl enable-linger "$user" || true; fi
