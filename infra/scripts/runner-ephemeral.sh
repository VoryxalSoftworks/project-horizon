#!/usr/bin/env bash
# Self-hosted GitHub Actions runner, one job per registration (docs/04-operations/self-hosted-runner.md).
#   runner-ephemeral.sh <owner/repo> [label]
# Each pass fetches a short-lived registration token with the operator's own `gh` login, registers an
# ephemeral runner, runs one job, then clears the job workspace. The token is never printed.
set -euo pipefail
repo="${1:?usage: runner-ephemeral.sh <owner/repo> [label]}"
label="${2:-horizon-wsl}"
dir="${RUNNER_DIR:-$HOME/actions-runner}"
cd "$dir"
trap 'echo "runner stopped"; exit 0' INT TERM
while true; do
  token="$(gh api -X POST "repos/$repo/actions/runners/registration-token" --jq .token)"
  ./config.sh --unattended --ephemeral --replace --url "https://github.com/$repo" --token "$token" \
    --name "$label-$(hostname)" --labels "$label" --work _work >/dev/null
  unset token
  ./run.sh || echo "run.sh exited with $?; re-registering"
  # Keep the tool cache (_tool) so setup-* actions stay fast; drop everything a job left behind.
  if [ -d _work ]; then find _work -mindepth 1 -maxdepth 1 ! -name _tool -exec rm -rf {} +; fi
done
