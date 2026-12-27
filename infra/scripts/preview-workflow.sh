#!/usr/bin/env bash
# The forecasting workflow on the preview (#152, docs/01-architecture/11-infrastructure.md §4): the local stack's
# services for the kind cluster, then a synthetic extract through upload, snapshot, run, holdout and export.
#   preview-workflow.sh cluster      create the kind cluster
#   preview-workflow.sh services     start the services, migrate, create a tenant; needs no cluster, so both run at once
#   preview-workflow.sh join         join the services to the cluster's network
#   preview-workflow.sh check <ns> <api-release>   sign a planner of the tenant in, run the workflow through the API
#   preview-workflow.sh schedule <ns> <api-release>   schedule that workflow's scope (#279), and stop one scheduler
#   preview-workflow.sh browser <ns> the same path in a browser, in a tenant of its own (apps/web/e2e, #87)
#   preview-workflow.sh scheduled <ns> <api-release>  the scheduler that is left started the run; after `browser`, whose
#                                time is most of the wait
#   preview-workflow.sh logs <ns>    the API's and the workers' logs, after a failure
#   preview-workflow.sh down         delete the cluster, stop the services and drop their data
# Run from the repository root, with uv and the backend's dev group (the driver and the synthetic generator);
# `browser` also with pnpm, the web app's dependencies and Playwright's Chromium.
set -euo pipefail
project=horizon-preview
services=(postgres clickhouse valkey minio temporal keycloak)
work="${RUNNER_TEMP:-/tmp}/horizon-preview"
compose() { docker compose -p "$project" -f infra/docker/compose.yaml "$@"; }
# The runner reaches the services on the local stack's ports, with the local stack's defaults.
# No pipe to `head`: it closes the pipe early, and `pipefail` then ends the script when kubectl still writes.
first_scheduler() {
  kubectl -n "$1" get pod -l app.kubernetes.io/name=horizon-scheduler -o jsonpath='pod/{.items[0].metadata.name}'
}
# api_and_token <ns> <api-release>: the API on port 18081 until the script ends, and a planner of the tenant signed in
# now: the realm's access tokens last five minutes.
api_and_token() {
  kubectl -n "$1" port-forward "svc/$2" 18081:80 >"$work/pf.log" 2>&1 &
  pf=$!; trap 'kill $pf 2>/dev/null || true' EXIT
  for _ in $(seq 1 30); do curl -fsS http://127.0.0.1:18081/healthz >/dev/null 2>&1 && break; sleep 1; done
  (cd backend/tests/core/http && uv run --project ../../.. --no-sync python keycloak_token.py \
    --tenant "$(cat "$work/tenant")" --roles planning-admin --out "$work/token")
}
scheduled_start() {
  uv run --project backend --no-sync python backend/tests/migrations/scheduled_start.py "$1" \
    --api-url http://127.0.0.1:18081 --token-file "$work/token" "${@:2}"
}
backend() { HORIZON_ENVIRONMENT=ci uv run --project backend --no-sync "$@"; }

case "${1:-}" in
  cluster)
    kind delete cluster --name preview  # a run killed before its `down` leaves one; without one this does nothing
    if (exec 3<>"/dev/tcp/127.0.0.1/5173") 2>/dev/null; then
      echo "port 5173 is in use on this runner (the web app's dev server?)" >&2
      exit 1
    fi
    kind create cluster --name preview --config infra/environments/preview/kind.yaml --wait 60s
    ;;
  join)
    for service in "${services[@]}"; do
      docker network connect --alias "$service" kind "$project-$service-1"
    done
    ;;
  services)
    # A run killed before its `down` (a lost runner) leaves containers and volumes: start clean.
    compose down -v --remove-orphans
    rm -rf "$work" && mkdir -p "$work"
    # The services publish the local stack's ports: say which one another process holds, rather than time out.
    for port in 5432 6379 7233 8080 8123 8233 9000 9900 9901; do
      if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
        echo "port $port is in use on this runner (a local stack, or another job's services)" >&2
        exit 1
      fi
    done
    compose up -d --wait "${services[@]}"
    backend python -m horizon.entrypoints.db_roles
    backend python tools/lake_local.py
    backend python tools/keycloak_local.py  # the secret create-tenant manages organizations with
    (cd backend && HORIZON_ENVIRONMENT=ci uv run --no-sync alembic upgrade head)
    backend python -m horizon.entrypoints.clickhouse_migrate
    created="$(backend python -m horizon.entrypoints.admin create-tenant --slug preview --name "Preview")"
    echo "$created"
    sed -n 's/^tenant created: \([0-9a-f-]*\) .*/\1/p' <<<"$created" >"$work/tenant"
    backend python -m horizon.synthetic --profile tiny --out "$work/synthetic" --overwrite
    ;;
  check)
    ns="$2"; release="$3"
    kubectl -n "$ns" rollout status deploy/horizon-worker --timeout=300s
    kubectl -n "$ns" wait pod -l app.kubernetes.io/name=horizon-worker --for=condition=Ready --timeout=120s
    api_and_token "$ns" "$release"
    # The pre-signed URLs name the storage as the cluster sees it (minio:9000); the runner reaches it on 9900.
    uv run --project backend --no-sync python backend/tests/migrations/workflow.py \
      --api-url http://127.0.0.1:18081 --token-file "$work/token" \
      --extract "$work/synthetic/erp/SD2.csv" --storage-address 127.0.0.1:9900
    ;;
  schedule)
    ns="$2"; release="$3"
    api_and_token "$ns" "$release"
    scheduled_start save --tenant "$(cat "$work/tenant")" >"$work/scheduled-run"
    # A replica that is told to stop ends by itself, well before it would be killed (120 s).
    pod="$(first_scheduler "$ns")"
    SECONDS=0
    kubectl -n "$ns" delete "$pod" --timeout=60s
    echo "$pod stopped in ${SECONDS}s; run $(cat "$work/scheduled-run") is scheduled"
    ;;
  scheduled)
    ns="$2"; release="$3"
    api_and_token "$ns" "$release"
    scheduled_start wait --run "$(cat "$work/scheduled-run")"
    ;;
  browser)
    ns="$2"
    kubectl -n "$ns" apply -f infra/environments/preview/edge.yaml
    kubectl -n "$ns" rollout status deploy/edge --timeout=60s
    # A tenant of its own: in the first one `check` has loaded the same extract and saved its columns.
    created="$(backend python -m horizon.entrypoints.admin create-tenant --slug "browser-$(date +%s)" --name "Browser")"
    tenant="$(sed -n 's/^tenant created: \([0-9a-f-]*\) .*/\1/p' <<<"$created")"
    (cd backend/tests/core/http && uv run --project ../../.. --no-sync python keycloak_token.py \
      --tenant "$tenant" --roles planning-admin --account-out "$work/account.env")
    set -a; source "$work/account.env"; set +a
    # The object store's links name it as the cluster sees it (minio:9000); the runner has it on 9900.
    HORIZON_E2E_URL=http://127.0.0.1:5173 HORIZON_E2E_HOST_RULES="MAP minio:9000 127.0.0.1:9900" \
      HORIZON_E2E_EXTRACT="$work/synthetic/erp/SD2.csv" pnpm --filter @horizon/web run e2e
    ;;
  logs)
    ns="$2"
    kubectl -n "$ns" get pods -o wide || true
    kubectl -n "$ns" describe pod -l app.kubernetes.io/name=horizon-worker || true  # restarts, OOM kills
    kubectl -n "$ns" describe pod -l app.kubernetes.io/name=horizon-scheduler || true
    kubectl -n "$ns" logs -l app.kubernetes.io/name=horizon-scheduler --prefix --tail=200 || true
    kubectl -n "$ns" logs job/horizon-migrations --tail=200 || true  # kept only when it failed
    kubectl -n "$ns" logs deploy/horizon-api --tail=200 || true
    kubectl -n "$ns" describe pod -l app=edge || true
    kubectl -n "$ns" logs deploy/edge --tail=100 || true
    kubectl -n "$ns" logs deploy/horizon-web --tail=100 || true
    kubectl -n "$ns" logs deploy/horizon-worker --all-containers --prefix --tail=200 || true
    ;;
  down)
    kind delete cluster --name preview || true
    compose down -v --remove-orphans
    rm -rf "$work"
    ;;
  *)
    echo "usage: $0 cluster | services | join | check <namespace> <api-release> | schedule <namespace> <api-release> | browser <namespace> | scheduled <namespace> <api-release> | logs <namespace> | down" >&2
    exit 2
    ;;
esac
