#!/usr/bin/env bash
# Deployment verification: the rollout is healthy and serves the expected build.
#   smoke.sh <namespace> <release> <expected-environment> [expected-commit]
set -euo pipefail
ns="$1"; release="$2"; want_env="$3"; want_commit="${4:-}"
kubectl -n "$ns" rollout status "deploy/$release" --timeout=180s
kubectl -n "$ns" port-forward "svc/$release" 18080:80 >/tmp/pf.log 2>&1 &
pf=$!; trap 'kill $pf 2>/dev/null || true' EXIT
for _ in $(seq 1 30); do curl -fsS http://127.0.0.1:18080/healthz >/dev/null 2>&1 && break; sleep 1; done
curl -fsS http://127.0.0.1:18080/healthz | grep -q '"ok"'
curl -fsS http://127.0.0.1:18080/readyz | grep -q '"ready"'
version="$(curl -fsS http://127.0.0.1:18080/version)"
echo "version: $version"
echo "$version" | grep -q "\"environment\":\"$want_env\"" || { echo "wrong environment"; exit 1; }
if [ -n "$want_commit" ]; then echo "$version" | grep -q "\"commit\":\"$want_commit\"" || { echo "wrong commit"; exit 1; }; fi
echo "smoke checks passed for $release in $ns ($want_env)"
