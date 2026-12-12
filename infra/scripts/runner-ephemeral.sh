#!/usr/bin/env bash
# Self-hosted GitHub Actions runner, one job per registration (docs/04-operations/self-hosted-runner.md).
#   runner-ephemeral.sh <owner/repo> [label]
# Several instances can share a label (the pool): give each its own RUNNER_DIR and RUNNER_NAME.
# Each pass fetches a short-lived registration token with the operator's own `gh` login, registers an
# ephemeral runner, runs one job, then clears the job workspace. Tokens are never printed.
set -euo pipefail
repo="${1:?usage: runner-ephemeral.sh <owner/repo> [label]}"
label="${2:-horizon-wsl}"
dir="${RUNNER_DIR:-$HOME/actions-runner}"
name="${RUNNER_NAME:-$label-$(hostname)}"
cd "$dir"

stop() {
  # An idle runner is still registered; remove it so no offline runner is left behind.
  if [ -f .runner ]; then
    ./config.sh remove --token "$(gh api -X POST "repos/$repo/actions/runners/remove-token" --jq .token)" \
      >/dev/null 2>&1 || echo "warning: remove the offline runner under Settings → Actions → Runners"
  fi
  echo "runner stopped"
  exit 0
}
trap stop INT TERM

forget() {
  # A runner killed without its trap (WSL shut down, the terminal closed) leaves its registration on disk, and
  # config.sh refuses to register over it. Remove it on GitHub if it still exists; drop the local files anyway.
  [ -f .runner ] || return 0
  ./config.sh remove --token "$(gh api -X POST "repos/$repo/actions/runners/remove-token" --jq .token)" \
    >/dev/null 2>&1 || true
  rm -f .runner .credentials .credentials_rsaparams
}

clean() {
  # Keep the tool cache (_tool) so setup-* actions stay fast; drop everything a job left behind.
  # Docker steps leave root-owned files, so fall back to a container; never let cleanup end the loop.
  [ -d _work ] || return 0
  find _work -mindepth 1 -maxdepth 1 ! -name _tool -exec rm -rf {} + 2>/dev/null && return 0
  docker run --rm -v "$dir/_work:/w" alpine:3 sh -c 'find /w -mindepth 1 -maxdepth 1 ! -name _tool -exec rm -rf {} +' \
    || echo "warning: could not clear $dir/_work"
}

while true; do
  forget
  token="$(gh api -X POST "repos/$repo/actions/runners/registration-token" --jq .token)"
  ./config.sh --unattended --ephemeral --replace --url "https://github.com/$repo" --token "$token" \
    --name "$name" --labels "$label" --work _work >/dev/null
  unset token
  ./run.sh || echo "run.sh exited with $?; re-registering"
  clean
done
