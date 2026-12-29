#!/usr/bin/env bash
# What is in the built images, for the internal admin console (#571, ADR-0031): only its own two contain it, its app's
# image has none of the customers' app, and its service refuses what belongs to another process.
#   console-images.sh [tag]    horizon-<role>:<tag>, `ci` by default; run after the images are built
set -euo pipefail
tag="${1:-ci}"
run() { docker run --rm --network none --read-only --tmpfs /tmp "$@"; }

finds_console='import importlib.util, sys; sys.exit(0 if importlib.util.find_spec("horizon_console") else 3)'
for role in api worker gateway console; do
  code=0; run --entrypoint python "horizon-$role:$tag" -c "$finds_console" || code=$?
  want=3; [ "$role" = console ] && want=0
  [ "$code" = "$want" ] || { echo "horizon-$role: looked for horizon_console, exit code $code and not $want" >&2; exit 1; }
done

# Each app calls its own service at a path that the other does not know.
calls() { run --entrypoint grep "horizon-$1:$tag" -rqF "$2" /usr/share/nginx/html; }
holds() { calls "$@" || { echo "horizon-$1: no $2 in its files" >&2; exit 1; }; }
lacks() {  # grep's 1 is "not there"; anything else is an error, not an answer
  local code=0; calls "$@" || code=$?
  [ "$code" = 1 ] || { echo "horizon-$1: looked for $2 and got $code, not 1" >&2; exit 1; }
}
holds web /v1/forecast-runs;          lacks web /console/v1/
holds console-web /console/v1/;       lacks console-web /v1/forecast-runs

# As in a deployed environment, with synthetic values: it stops, says which variable, and never the value.
refuses() {  # refuses <variable> <value>
  local said code=0
  said="$(run -e HORIZON_ENVIRONMENT=production -e HORIZON_PG_HOST=postgres.invalid -e HORIZON_PG_USER=console_rt \
    -e HORIZON_PG_PASSWORD=synthetic -e HORIZON_PLATFORM_OIDC_ISSUER=https://id.invalid/realms/horizon-platform \
    -e "$1=$2" --stop-timeout 1 "horizon-console:$tag" timeout 30 \
    uvicorn horizon_console.app:app --host 127.0.0.1 --port 8000 2>&1)" || code=$?
  [ "$code" != 0 ] && [ "$code" != 124 ] && grep -q "$1" <<<"$said" && ! grep -qF "$2" <<<"$said" && return
  echo "horizon-console did not refuse $1 as it should (exit code $code):" >&2; echo "$said" >&2; exit 1
}
refuses HORIZON_GRANT_KEY synthetic-grant-key
refuses HORIZON_PG_USER api_rt

echo "only the admin console's own images contain it, and its service refuses another process's credentials"
