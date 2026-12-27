#!/usr/bin/env bash
# Stops the workers whose old version must not run during a migration or beside the new version, and starts them again
# when the deploy fails (docs/04-operations/workers.md §4).
#   stop-workers.sh stop <namespace> <release>    before `helm upgrade`, which gives them their replicas back
#   stop-workers.sh start <namespace> <release>   after a deploy that failed, whatever Helm did: only what is at 0
# On every deploy, not when a release asks for it: a forgotten request would lock wrong audit digests for years, or
# write over locked cells of a plan. Their work waits in Temporal.
set -euo pipefail
usage="usage: $0 stop | start <namespace> <release>"
action="${1:?$usage}"; ns="${2:?$usage}"; release="${3:?$usage}"
workers=(audit projection)        # the chart's worker.dedicated
before=horizon.dev/replicas-before-deploy  # an annotation: how many to start again

# Prints nothing for a Deployment that does not exist: the first deploy to an environment has nothing to stop.
field() { kubectl -n "$ns" get deployment "$1" --ignore-not-found -o jsonpath="$2"; }

case "$action" in
  stop)
    for worker in "${workers[@]}"; do
      name="$release-worker-$worker"
      replicas="$(field "$name" '{.spec.replicas}')"
      [ -n "$replicas" ] || { echo "$name: not deployed yet"; continue; }
      # At 0 already, a deploy before this one was killed between its two steps: its annotation still says how many.
      if [ "$replicas" != 0 ]; then
        kubectl -n "$ns" annotate deployment "$name" --overwrite "$before=$replicas"
        kubectl -n "$ns" scale deployment "$name" --replicas=0
      fi
    done
    for worker in "${workers[@]}"; do
      # Longer than the pods' grace period. A pod that is still there fails the deploy before anything has changed.
      kubectl -n "$ns" wait pod --for=delete --timeout=120s \
        -l "app.kubernetes.io/name=horizon-worker-$worker,app.kubernetes.io/instance=$release"
      echo "$release-worker-$worker: no pod runs"
    done
    ;;
  start)
    failed=0
    for worker in "${workers[@]}"; do  # one that cannot start does not keep the other down
      name="$release-worker-$worker"
      replicas="$(field "$name" '{.spec.replicas}')" || { failed=1; continue; }
      [ "$replicas" = 0 ] || { echo "$name: ${replicas:-not deployed}, nothing to start"; continue; }
      wanted="$(field "$name" '{.metadata.annotations.horizon\.dev/replicas-before-deploy}')" || { failed=1; continue; }
      [[ "$wanted" =~ ^[1-9][0-9]*$ ]] || wanted=1  # no record of it: one is enough to go on
      kubectl -n "$ns" scale deployment "$name" --replicas="$wanted" || failed=1
    done
    exit "$failed"
    ;;
  *) echo "$usage" >&2; exit 2 ;;
esac
