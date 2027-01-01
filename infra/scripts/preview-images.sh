#!/usr/bin/env bash
# What the CI `preview` job prepares at once (docs/01-architecture/11-infrastructure.md §4): the images, their checks, the
# cluster, the services and the browser. Each part starts as soon as what it needs is there, so the job waits only for the
# slowest (#609). A part that fails or hangs fails the job, which then prints that part's log.
#   preview-images.sh store            Docker's classic image store, on GitHub's own runners only
#   preview-images.sh prepare <commit> every part below; ends when the last one has ended
#   preview-images.sh summary          the time of each part and the size of each image, in the job's summary
#   preview-images.sh part <name> <commit>  one part; `prepare` runs it
# macOS runs the tests of this script with its own bash 3.2: no associative arrays, and an array that may be empty is read
# as ${name[@]+"${name[@]}"}, as `set -u` refuses it there.
# Run from the repository root. `prepare` needs uv, pnpm, kind and the backend's environment.
set -euo pipefail
images=(api worker gateway web console console-web)
loaded=(api worker web console console-web)  # what the cluster runs; the gateway is only checked here
parts=("${images[@]/#/image-}" cluster services browser load check-gateway check-worker check-console)
state="${RUNNER_TEMP:-/tmp}/horizon-preview-images"  # <part>.log, <part>.done or <part>.failed, times
limit="${HORIZON_PREVIEW_PART_LIMIT:-900}"  # seconds for one part, with its waits: below the job's own limit

# needs <part>...: waits until they have ended well. The part's own limit ends the wait.
needs() {
  local part
  for part in "$@"; do
    until [ -e "$state/$part.done" ]; do
      if [ -e "$state/$part.failed" ]; then echo "not run: $part failed" >&2; return 1; fi
      sleep 0.2
    done
  done
}

run_part() {
  local role code
  case "$1" in
    image-*)
      role="${1#image-}"
      docker build --progress plain -f "infra/docker/$role.Dockerfile" --build-arg "HORIZON_COMMIT=$2" -t "horizon-$role:ci" .
      ;;
    cluster) bash infra/scripts/preview-workflow.sh cluster ;;
    services) HORIZON_PREVIEW_TIMES="$state/times" bash infra/scripts/preview-workflow.sh services ;;
    browser)
      # The browser that the pinned Playwright drives, without a window. A hosted runner has the libraries it needs.
      local libraries=()
      if [ "${RUNNER_ENVIRONMENT:-}" = self-hosted ]; then libraries=(--with-deps); fi
      pnpm install --frozen-lockfile --filter @horizon/web... --filter @horizon/console... --filter @horizon/portal...
      pnpm --filter @horizon/web exec playwright install --only-shell ${libraries[@]+"${libraries[@]}"} chromium
      ;;
    load)  # each image as soon as it is built, one at a time
      needs cluster
      local waiting=("${loaded[@]}") later
      while [ "${#waiting[@]}" -gt 0 ]; do
        later=()
        for role in "${waiting[@]}"; do
          if [ -e "$state/image-$role.failed" ]; then echo "not loaded: image-$role failed" >&2; return 1; fi
          if [ -e "$state/image-$role.done" ]; then
            # As `kind load` does it, without the file of the whole image that it writes first.
            docker save "horizon-$role:ci" | docker exec --privileged -i preview-control-plane \
              ctr --namespace=k8s.io images import --all-platforms --digests --snapshotter=overlayfs -
          else
            later+=("$role")
          fi
        done
        waiting=(${later[@]+"${later[@]}"})
        sleep 0.2
      done
      ;;
    check-gateway)  # it starts, answers its probes and refuses a request without a certificate
      needs image-gateway
      docker run -d --name gateway --read-only --tmpfs /tmp -p 127.0.0.1:8001:8000 horizon-gateway:ci
      for _ in $(seq 30); do curl -fsS http://127.0.0.1:8001/healthz && break; sleep 1; done
      curl -fsS http://127.0.0.1:8001/healthz
      code=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'content-type: application/json' -d '{}' \
        http://127.0.0.1:8001/agent/v1/heartbeat)
      test "$code" = 401 || { echo "the gateway answered $code without a certificate, not 401" >&2; docker logs gateway; return 1; }
      docker rm -f gateway
      ;;
    check-worker)  # it can run the pretrained model: preview has no weights, so no run there loads it (#298)
      needs image-worker
      docker run --rm --network none --read-only --tmpfs /tmp --entrypoint python horizon-worker:ci \
        -c 'import horizon.ml.foundation.chronos'
      ;;
    check-console)  # only the admin console's images contain it, and it refuses other processes' credentials (#571)
      needs "${images[@]/#/image-}"
      bash infra/scripts/console-images.sh
      ;;
    *) echo "no part is called $1" >&2; return 2 ;;
  esac
}

# start <part> <commit>: in the background, in a process of its own, with its output in a file and an end in every case.
# The limit is kept here, as macOS has no `timeout`.
start() {
  local code=0 begun=$SECONDS process guard
  set -m  # a process group for each of the two, so that what a part started is stopped with it
  bash "$0" part "$1" "$2" >"$state/$1.log" 2>&1 &
  process=$!
  {
    sleep "$limit"
    touch "$state/$1.late"
    kill -TERM -- "-$process"
    sleep 10
    kill -KILL -- "-$process"
  } >/dev/null 2>&1 &
  guard=$!
  set +m
  wait "$process" || code=$?
  kill -TERM -- "-$guard" 2>/dev/null || true
  if [ -e "$state/$1.late" ]; then kill -KILL -- "-$process" 2>/dev/null || true; fi  # what ignored the first signal
  if [ "$code" = 0 ] && [ ! -e "$state/$1.late" ]; then
    echo "$1 $((SECONDS - begun))" >>"$state/times"
    touch "$state/$1.done"
  else
    if [ -e "$state/$1.late" ]; then echo "stopped: longer than $limit s" >>"$state/$1.log"; fi
    touch "$state/$1.failed"
  fi
}

case "${1:-}" in
  store)
    # Docker 29's default store compresses every layer that is built and keeps an unpacked copy too. These images never
    # leave the runner, so that is a minute or more for nothing. It restarts Docker: never on somebody's PC.
    if [ "${RUNNER_ENVIRONMENT:-}" != github-hosted ]; then
      echo "only for GitHub's own runners: this restarts Docker" >&2
      exit 1
    fi
    if [ "$(docker info -f '{{.Driver}}')" != overlay2 ]; then
      settings="$(sudo cat /etc/docker/daemon.json 2>/dev/null || echo '{}')"
      python3 -c '
import json, sys
settings = json.loads(sys.argv[1] or "{}")
settings.setdefault("features", {})["containerd-snapshotter"] = False
print(json.dumps(settings))
' "$settings" | sudo tee /etc/docker/daemon.json >/dev/null
      sudo systemctl restart docker
    fi
    driver="$(docker info -f '{{.Driver}}')"
    if [ "$driver" != overlay2 ]; then
      echo "Docker uses the store $driver and not overlay2. If it no longer has the classic store, remove this step" >&2
      exit 1
    fi
    echo "Docker keeps images in its classic store ($driver)"
    ;;
  prepare)
    commit="${2:?usage: $0 prepare <commit>}"
    rm -rf "$state" && mkdir -p "$state"
    for part in "${parts[@]}"; do start "$part" "$commit" & done
    wait
    failed=0
    for part in "${parts[@]}"; do
      if [ -e "$state/$part.done" ]; then
        # The next person who looks for what is slow has the time of each layer here.
        case "$part" in image-*) echo "::group::$part"; cat "$state/$part.log"; echo "::endgroup::" ;; esac
      else
        failed=1
        echo "::error::$part failed"
        cat "$state/$part.log"
      fi
    done
    sort -k2 -n "$state/times" || true
    exit "$failed"
    ;;
  part)
    run_part "${2:?}" "${3:?}"
    ;;
  summary)
    {
      echo "### What the preview prepared"
      echo
      echo "| Part | Seconds, with its waits |"
      echo "|---|---|"
      sort -k2 -n -r "$state/times" | while read -r part seconds; do echo "| $part | $seconds |"; done
      echo
      echo "| Image | MB, unpacked |"
      echo "|---|---|"
      for role in "${images[@]}"; do
        echo "| $role | $(($(docker image inspect -f '{{.Size}}' "horizon-$role:ci") / 1000000)) |"
      done
    } >>"${GITHUB_STEP_SUMMARY:-/dev/stdout}"
    ;;
  *)
    echo "usage: $0 store | prepare <commit> | summary | part <name> <commit>" >&2
    exit 2
    ;;
esac
