#!/usr/bin/env bash
# Deployment verification: every role of the release is rolled out, healthy and serves the expected build.
#   smoke.sh <namespace> <release> <expected-environment> [expected-commit]
# The release is the `horizon` chart (infra/helm/horizon): <release>-api, <release>-web, <release>-scheduler, whose pods
# are ready once a tick of theirs has worked, and the workers: <release>-worker, the shared pod, and one Deployment for
# each queue with a worker of its own. A worker is ready once it reached Temporal, the grant key and the database.
# And <release>-console, the internal admin console, and <release>-provisioner, which creates the tenants asked for there,
# in an environment that has them on.
set -euo pipefail
ns="$1"; release="$2"; want_env="$3"; want_commit="${4:-}"

own=(default billing audit notifications webhooks identity projection)  # the chart's worker.dedicated
workers=(worker "${own[@]/#/worker-}")
# The provisioner is ready once a look for requests has worked.
provisioner="$(kubectl -n "$ns" get deployment "$release-provisioner" --ignore-not-found -o name)"
for role in api "${workers[@]}" web scheduler ${provisioner:+provisioner}; do
  kubectl -n "$ns" rollout status "deploy/$release-$role" --timeout=300s
done

pids=()
trap 'kill "${pids[@]}" 2>/dev/null || true' EXIT
forward() {  # forward <service> <local port>, or forward <deployment> <local port> deploy <port of its pod>
  kubectl -n "$ns" port-forward "${3:-svc}/$1" "$2:${4:-80}" >"/tmp/pf-$1.log" 2>&1 &
  pids+=($!)
  for _ in $(seq 1 30); do curl -fsS "http://127.0.0.1:$2/healthz" >/dev/null 2>&1 && return; sleep 1; done
  echo "${3:-svc}/$1: no answer on /healthz after 30 s"; cat "/tmp/pf-$1.log"; exit 1
}

# api: up, ready (its dependencies answer), and the expected environment and commit.
forward "$release-api" 18080
# Every answer goes into a variable first: `curl | grep -q` fails under pipefail when grep finds its text and leaves
# before curl has written everything.
health="$(curl -fsS http://127.0.0.1:18080/healthz)"
grep -q '"ok"' <<<"$health" || { echo "api: not healthy: $health"; exit 1; }
ready="$(curl -fsS http://127.0.0.1:18080/readyz)"
grep -q '"ready"' <<<"$ready" || { echo "api: not ready: $ready"; exit 1; }
version="$(curl -fsS http://127.0.0.1:18080/version)"
echo "api version: $version"
grep -q "\"environment\":\"$want_env\"" <<<"$version" || { echo "api: wrong environment"; exit 1; }
if [ -n "$want_commit" ]; then grep -q "\"commit\":\"$want_commit\"" <<<"$version" || { echo "api: wrong commit"; exit 1; }; fi

# workers, scheduler and provisioner: every container is ready (the shared worker pod has one for each of its queues) and has not restarted.
for role in "${workers[@]}" scheduler ${provisioner:+provisioner}; do
  pods="app.kubernetes.io/name=horizon-$role,app.kubernetes.io/instance=$release"
  kubectl -n "$ns" wait pod -l "$pods" --for=condition=Ready --timeout=120s
  restarts="$(kubectl -n "$ns" get pod -l "$pods" \
    -o jsonpath='{range .items[*].status.containerStatuses[*]}{.restartCount}{"\n"}{end}' | sort -n | tail -1)"
  [ "${restarts:-0}" = 0 ] || { echo "$role: a container restarted ($restarts)"; exit 1; }
done

# web: serves the app, and the expected commit.
forward "$release-web" 18081
page="$(curl -fsS http://127.0.0.1:18081/)"
grep -q '<div id="root">' <<<"$page" || { echo "web: no app at /"; exit 1; }
headers="$(curl -fsS -o /dev/null -D - http://127.0.0.1:18081/)"
grep -qi "^content-security-policy:.*script-src 'self';" <<<"$headers" \
  || { echo "web: no Content-Security-Policy at /"; exit 1; }
web_version="$(curl -fsS http://127.0.0.1:18081/version.json)"
echo "web version: $web_version"
if [ -n "$want_commit" ]; then grep -q "\"commit\":\"$want_commit\"" <<<"$web_version" || { echo "web: wrong commit"; exit 1; }; fi

# console, where the release has it: the app of the expected commit, and a service behind it that is ready and lets
# nobody in without a token. It has no Service, so this is also the way a person reaches it.
console="$(kubectl -n "$ns" get deployment "$release-console" --ignore-not-found -o name)"
if [ -n "$console" ]; then
  kubectl -n "$ns" rollout status "deploy/$release-console" --timeout=300s
  forward "$release-console" 18082 deploy 8080
  console_ready="$(curl -fsS http://127.0.0.1:18082/readyz)"
  grep -q '"ready"' <<<"$console_ready" || { echo "console: not ready: $console_ready"; exit 1; }
  console_headers="$(curl -fsS -o /dev/null -D - http://127.0.0.1:18082/)"
  grep -qi "^content-security-policy:.*script-src 'self';" <<<"$console_headers" \
    || { echo "console: no Content-Security-Policy at /"; exit 1; }
  console_version="$(curl -fsS http://127.0.0.1:18082/version.json)"
  echo "console version: $console_version"
  if [ -n "$want_commit" ]; then grep -q "\"commit\":\"$want_commit\"" <<<"$console_version" || { echo "console: wrong commit"; exit 1; }; fi
  refused="$(curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:18082/console/v1/tenants)"
  [ "$refused" = 401 ] || { echo "console: answered $refused without a token, not 401"; exit 1; }
fi

echo "smoke checks passed for $release in $ns ($want_env): api, ${#workers[@]} workers, web, scheduler${console:+, console}${provisioner:+, provisioner}"
