#!/usr/bin/env bash
# The forecasting workflow on the preview (#152, docs/01-architecture/11-infrastructure.md §4): the local stack's
# services for the kind cluster, then a synthetic extract through upload, snapshot, run, holdout and export.
#   preview-workflow.sh cluster      create the kind cluster
#   preview-workflow.sh services     start the services, migrate, create a tenant; needs no cluster, so both run at once
#   preview-workflow.sh join         join the services to the cluster's network
#   preview-workflow.sh network <ns>   the webhooks worker reaches the database, and not the cache (#510)
#   preview-workflow.sh check <ns> <api-release>   a webhook (#510), then sign a planner of the tenant in and run the workflow
#                                through the API, with `network` and `invitation` beside it
#   preview-workflow.sh invitation   the identity worker invites a member (#510); `check` runs it, over its way to the API
#   preview-workflow.sh schedule <ns> <api-release>   schedule that workflow's scope (#279), and stop one scheduler;
#                                after `browser`, whose forecast would compete with the run for the processor (#609)
#   preview-workflow.sh browser <ns> the same path in a browser, in a tenant of its own (apps/web/e2e, #87), with
#                                `console-network`, `console` and `portal` beside it
#   preview-workflow.sh console-network <ns>  the console and the provisioner reach the database and not the cache, and no
#                                other pod reaches the console (#571)
#   preview-workflow.sh console <ns> the internal admin console (#548, #571): nothing of it at the public entry, then its
#                                images in a browser with a virtual security key (apps/console/e2e), where it also asks
#                                for a tenant that the provisioner creates (#589); `browser` runs it, once the public
#                                entry is there
#   preview-workflow.sh portal       the supplier portal in a browser, with the keyboard only (apps/portal/e2e, #611), from
#                                the checkout, as it has no image yet; `browser` runs it
#   preview-workflow.sh created <ns> <api-release> <slug>  that tenant is whole in every store, and a member of it signs
#                                in to the API; `console` runs it
#   preview-workflow.sh scheduled <ns> <api-release>  the scheduler that is left started the run; last, since the
#                                steps before it take most of the wait
#   preview-workflow.sh queues <ns>  every queue with a worker of its own has finished a workflow (#510); after `check`
#   preview-workflow.sh stopped <ns> <release>  the deploy's stop of two workers, and the upgrade that starts them (#510)
#   preview-workflow.sh logs <ns>    the API's and the workers' logs, after a failure
#   preview-workflow.sh down         delete the cluster, stop the services and drop their data
# Run from the repository root, with uv and the backend's dev group (the driver and the synthetic generator);
# `browser`, `console` and `portal` also with pnpm, the web apps' dependencies and Playwright's Chromium.
set -euo pipefail
project=horizon-preview
services=(postgres clickhouse valkey minio temporal mailpit keycloak)
work="${RUNNER_TEMP:-/tmp}/horizon-preview"
compose() { docker compose -p "$project" -f infra/docker/compose.yaml "$@"; }
# The runner reaches the services on the local stack's ports, with the local stack's defaults.
# No pipe to `head`: it closes the pipe early, and `pipefail` then ends the script when kubectl still writes.
first_scheduler() {
  kubectl -n "$1" get pod -l app.kubernetes.io/name=horizon-scheduler -o jsonpath='pod/{.items[0].metadata.name}'
}
# api_and_token <ns> <api-release> [role]: `api`, then `token`.
# api <ns> <api-release>: the API on port 18081 until the script ends.
# token [role] [file]: a new user of the tenant, a planner unless the role says otherwise, signed in now: the realm's access
# tokens last five minutes. The tenant is the one of `services`, unless `tenant_file` names another.
tenant_file="$work/tenant"
api_and_token() { api "$1" "$2"; token "${3:-planning-admin}"; }
api() {
  kubectl -n "$1" port-forward "svc/$2" 18081:80 >"$work/pf.log" 2>&1 &
  pf=$!; trap finish EXIT
  for _ in $(seq 1 30); do curl -fsS http://127.0.0.1:18081/healthz >/dev/null 2>&1 && break; sleep 1; done
}
token() {
  (cd backend/tests/core/http && uv run --project ../../.. --no-sync python keycloak_token.py \
    --tenant "$(cat "$tenant_file")" --roles "${1:-planning-admin}" --out "${2:-$work/token}")
}
scheduled_start() {
  uv run --project backend --no-sync python backend/tests/migrations/scheduled_start.py "$1" \
    --api-url http://127.0.0.1:18081 --token-file "$work/token" "${@:2}"
}
# reaches_the_database_only <ns> <deployment> <its name> [kubectl exec's options]: its NetworkPolicy lets it reach
# PostgreSQL and not Valkey. The pods have Python and no shell tools. A refused packet is dropped, so that one times out.
reaches_the_database_only() {
  kubectl -n "$1" exec "$2" "${@:4}" -- python -c '
import socket, sys
socket.create_connection(("postgres", 5432), timeout=5).close()
address = socket.gethostbyname("valkey")
try:
    socket.create_connection((address, 6379), timeout=3).close()
except OSError:
    print(f"{sys.argv[1]} reaches the database and not the cache")
else:
    sys.exit(f"{sys.argv[1]} reached the cache: is its NetworkPolicy enforced?")
' "$3"
}
backend() { HORIZON_ENVIRONMENT=ci uv run --project backend --no-sync "$@"; }
# beside <command> <arguments>: another command of this script in the background, for checks that mostly wait (#609).
# joined: waits for them all, prints what each said, and fails when one failed. When the step fails first, `finish` still
# prints them.
besides=()  # "<process> <command>" each; bash 3.2 has no associative arrays (preview-images.sh says why that counts)
beside() {
  bash "$0" "$@" >"$work/$1.log" 2>&1 &
  besides+=("$! $1"); trap finish EXIT
}
joined() {
  local code=0 name ended each waiting=(${besides[@]+"${besides[@]}"})
  besides=()
  for each in ${waiting[@]+"${waiting[@]}"}; do
    name="${each#* }"
    ended=0
    wait "${each%% *}" || ended=$?
    cat "$work/$name.log"
    if [ "$ended" != 0 ]; then code=1; echo "::error::$name failed"; fi
  done
  return "$code"
}
finish() {
  local code=$?
  joined || true  # before the way to the API closes, which `invitation` uses
  if [ -n "${pf:-}" ]; then kill "$pf" 2>/dev/null || true; fi
  exit "$code"
}
# stage <name>: writes how long the stage before it took where preview-images.sh asks for it.
stage() {
  if [ -n "${stage_name:-}" ]; then echo "services:$stage_name $((SECONDS - stage_start))" >>"${HORIZON_PREVIEW_TIMES:-/dev/null}"; fi
  stage_name="$1"; stage_start=$SECONDS
}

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
    for port in 1025 5432 6379 7233 8025 8080 8123 8233 9000 9900 9901; do
      if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
        echo "port $port is in use on this runner (a local stack, or another job's services)" >&2
        exit 1
      fi
    done
    stage pull
    compose pull --quiet --policy missing "${services[@]}"
    stage start
    compose up -d --wait "${services[@]}"
    stage settings
    backend python -m horizon.entrypoints.db_roles
    backend python tools/lake_local.py
    backend python tools/keycloak_local.py  # the secret create-tenant manages organizations with
    stage migrations
    (cd backend && HORIZON_ENVIRONMENT=ci uv run --no-sync alembic upgrade head)
    backend python -m horizon.entrypoints.clickhouse_migrate
    stage tenant
    created="$(backend python -m horizon.entrypoints.admin create-tenant --slug preview --name "Preview")"
    echo "$created"
    sed -n 's/^tenant created: \([0-9a-f-]*\) .*/\1/p' <<<"$created" >"$work/tenant"
    backend python -m horizon.synthetic --profile tiny --out "$work/synthetic" --overwrite
    stage end
    ;;
  network)
    reaches_the_database_only "$2" deploy/horizon-worker-webhooks "the webhooks worker"
    ;;
  invitation)
    uv run --project backend --no-sync python backend/tests/migrations/queues.py invitation \
      --tenant "$(cat "$work/tenant")" --api-url http://127.0.0.1:18081 --token-file "$work/admin-token"
    ;;
  check)
    ns="$2"; release="$3"
    beside network "$ns"
    api "$ns" "$release"
    # Before the run, which it is told about.
    token tenant-admin "$work/admin-token"
    uv run --project backend --no-sync python backend/tests/migrations/queues.py webhook \
      --tenant "$(cat "$work/tenant")" --api-url http://127.0.0.1:18081 --token-file "$work/admin-token"
    token
    # The planner is in the tenant's list of members, where the notifications worker finds the address of its mail.
    backend python -m horizon.entrypoints.admin members-sync --tenant "$(cat "$work/tenant")"
    beside invitation  # after the sync, which would see a member who is half made
    # The pre-signed URLs name the storage as the cluster sees it (minio:9000); the runner reaches it on 9900.
    uv run --project backend --no-sync python backend/tests/migrations/workflow.py \
      --api-url http://127.0.0.1:18081 --token-file "$work/token" \
      --extract "$work/synthetic/erp/SD2.csv" --storage-address 127.0.0.1:9900
    joined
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
  queues)
    HORIZON_ENVIRONMENT=ci uv run --project backend --no-sync python backend/tests/migrations/queues.py after \
      --tenant "$(cat "$work/tenant")"
    # The most memory each has used, to compare with the requests and limits of the values.
    for worker in default billing audit notifications webhooks identity projection; do
      peak="$(kubectl -n "$2" exec "deploy/horizon-worker-$worker" -- cat /sys/fs/cgroup/memory.peak || echo 0)"
      echo "memory peak of $worker: $((peak / 1048576)) MiB"
    done
    ;;
  stopped)
    ns="$2"; release="$3"
    bash infra/scripts/stop-workers.sh stop "$ns" "$release"
    helm upgrade "$release" infra/helm/horizon --namespace "$ns" --reuse-values --force-conflicts \
      --atomic --wait --timeout 6m >/dev/null
    for worker in audit projection; do
      # Not `rollout status` alone, which is content with a Deployment that wants no pod.
      ready="$(kubectl -n "$ns" get deployment "$release-worker-$worker" -o jsonpath='{.spec.replicas} {.status.readyReplicas}')"
      [ "$ready" = "1 1" ] || { echo "$release-worker-$worker did not come back (wanted, ready: $ready)" >&2; exit 1; }
    done
    echo "the audit and projection workers stopped, and the upgrade started them again"
    ;;
  browser)
    ns="$2"
    beside console-network "$ns"
    kubectl -n "$ns" apply -f infra/environments/preview/edge.yaml
    kubectl -n "$ns" rollout status deploy/edge --timeout=60s
    # A tenant of its own: in the first one `check` has loaded the same extract and saved its columns.
    created="$(backend python -m horizon.entrypoints.admin create-tenant --slug "browser-$(date +%s)" --name "Browser")"
    tenant="$(sed -n 's/^tenant created: \([0-9a-f-]*\) .*/\1/p' <<<"$created")"
    # A demand planner too: the browser test changes a plan from Excel, which takes consensus.edit.
    (cd backend/tests/core/http && uv run --project ../../.. --no-sync python keycloak_token.py \
      --tenant "$tenant" --roles planning-admin demand-planner --account-out "$work/account.env")
    beside portal
    beside console "$ns"  # before the next line, whose settings are for the other browser
    set -a; source "$work/account.env"; set +a
    # The object store's links name it as the cluster sees it (minio:9000); the runner has it on 9900.
    HORIZON_E2E_URL=http://127.0.0.1:5173 HORIZON_E2E_HOST_RULES="MAP minio:9000 127.0.0.1:9900" \
      HORIZON_E2E_EXTRACT="$work/synthetic/erp/SD2.csv" pnpm --filter @horizon/web run e2e
    joined
    ;;
  console-network)
    ns="$2"
    address="$(kubectl -n "$ns" get pod -l app.kubernetes.io/name=horizon-console -o jsonpath='{.items[0].status.podIP}')"
    reaches_the_database_only "$ns" deploy/horizon-console "the console" -c service
    reaches_the_database_only "$ns" deploy/horizon-provisioner "the provisioner"
    # The API pod has no policy of its own, so what stops it is the console's.
    kubectl -n "$ns" exec deploy/horizon-api -- python -c '
import socket, sys
for port in (8080, 8000):
    try:
        socket.create_connection((sys.argv[1], port), timeout=3).close()
    except OSError:
        continue
    sys.exit(f"another pod reached the console on port {port}")
print("no other pod reaches the console")
' "$address"
    ;;
  console)
    ns="$2"
    SECONDS=0
    # The public entry (edge.yaml) has nothing of it: the first path is a page of the customers' app, the second no route.
    app="$(curl -sS -o /dev/null -w '%{http_code} %{content_type}' http://127.0.0.1:5173/console/v1/plans)"
    api="$(curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:5173/api/console/v1/plans)"
    [[ "$app" == "200 text/html"* && "$api" = 404 ]] || { echo "the public entry answered '$app' and '$api' for the console" >&2; exit 1; }
    # The way in of docs/04-operations/admin-console.md §3, at the address that the realm sends people back to.
    kubectl -n "$ns" port-forward deploy/horizon-console 5174:8080 >"$work/console-pf.log" 2>&1 &
    pf=$!; trap 'kill $pf 2>/dev/null || true' EXIT
    for _ in $(seq 1 30); do curl -fsS http://127.0.0.1:5174/readyz >/dev/null 2>&1 && break; sleep 1; done
    slug="asked-$(date +%s)"
    HORIZON_E2E_DEPLOYED=1 HORIZON_E2E_TENANT=preview HORIZON_E2E_NEW_TENANT="$slug" \
      pnpm --filter @horizon/console run e2e || { cat "$work/console-pf.log"; exit 1; }
    bash "$0" created "$ns" horizon-api "$slug"  # a process of its own, with a port-forward of its own
    peak="$(kubectl -n "$ns" exec deploy/horizon-console -c service -- cat /sys/fs/cgroup/memory.peak || echo 0)"
    door="$(kubectl -n "$ns" exec deploy/horizon-console -c web -- cat /sys/fs/cgroup/memory.peak || echo 0)"
    echo "memory peak of the console: service $((peak / 1048576)) MiB, nginx $((door / 1048576)) MiB"
    made="$(kubectl -n "$ns" exec deploy/horizon-provisioner -- cat /sys/fs/cgroup/memory.peak || echo 0)"
    echo "memory peak of the provisioner: $((made / 1048576)) MiB"
    echo "the admin console's browser test took ${SECONDS}s, with the tenant it asked for"
    ;;
  portal)
    SECONDS=0
    HORIZON_ENVIRONMENT=ci pnpm --filter @horizon/portal run e2e
    echo "the supplier portal's browser test took ${SECONDS}s"
    ;;
  created)
    ns="$2"; release="$3"; slug="$4"
    SECONDS=0
    tenant_file="$work/asked-tenant"
    backend python backend/tests/migrations/console_tenant.py --slug "$slug" >"$tenant_file"
    api_and_token "$ns" "$release" viewer
    # By a file and not an argument, which every process on the runner could read.
    me="$(curl -fsS -H @<(printf 'Authorization: Bearer %s' "$(cat "$work/token")") http://127.0.0.1:18081/v1/me)"
    grep -q "$(cat "$tenant_file")" <<<"$me" || { echo "a member of the tenant $slug signed in to another one: $me" >&2; exit 1; }
    echo "the tenant $slug, asked for in the console, is whole, and a member of it signs in (${SECONDS}s)"
    ;;
  logs)
    ns="$2"
    kubectl -n "$ns" get pods -o wide || true
    kubectl -n "$ns" describe pod -l app.kubernetes.io/name=horizon-worker || true  # restarts, OOM kills
    kubectl -n "$ns" describe pod -l app.kubernetes.io/component=worker || true  # those of one queue each
    kubectl -n "$ns" describe pod -l app.kubernetes.io/name=horizon-scheduler || true
    kubectl -n "$ns" logs -l app.kubernetes.io/name=horizon-scheduler --prefix --tail=200 || true
    kubectl -n "$ns" logs job/horizon-migrations --tail=200 || true  # kept only when it failed
    kubectl -n "$ns" logs deploy/horizon-api --tail=200 || true
    kubectl -n "$ns" describe pod -l app=edge || true
    kubectl -n "$ns" logs deploy/edge --tail=100 || true
    kubectl -n "$ns" logs deploy/horizon-web --tail=100 || true
    kubectl -n "$ns" describe pod -l app.kubernetes.io/name=horizon-console || true
    kubectl -n "$ns" logs deploy/horizon-console --all-containers --prefix --tail=200 || true
    kubectl -n "$ns" describe pod -l app.kubernetes.io/name=horizon-provisioner || true
    kubectl -n "$ns" logs deploy/horizon-provisioner --tail=200 || true
    kubectl -n "$ns" logs deploy/horizon-worker --all-containers --prefix --tail=200 || true
    kubectl -n "$ns" logs -l app.kubernetes.io/component=worker --prefix --tail=200 --max-log-requests=20 || true
    ;;
  down)
    kind delete cluster --name preview || true
    compose down -v --remove-orphans
    rm -rf "$work"
    ;;
  *)
    echo "usage: $0 cluster | services | join | network <namespace> | invitation | check <namespace> <api-release> | schedule <namespace> <api-release> | browser <namespace> | console-network <namespace> | console <namespace> | portal | created <namespace> <api-release> <slug> | scheduled <namespace> <api-release> | queues <namespace> | stopped <namespace> <release> | logs <namespace> | down" >&2
    exit 2
    ;;
esac
