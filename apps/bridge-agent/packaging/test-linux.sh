#!/usr/bin/env bash
# Installs, updates and removes the Linux packages in throwaway containers with systemd: Debian for the .deb, Rocky Linux for the
# .rpm. <folder> holds the releases 1.0.0 and 1.1.0 of packaging/build.sh, linux/package.sh and sign.sh, and package.asc, the
# public half of the OpenPGP key that signed the packages.
#   packaging/test-linux.sh <folder>
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash leaves the containers' paths alone
releases=$1
cd "$(dirname "$0")/.."
mkdir -p "$releases/tests"
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go test -c -o "$releases/tests/packaging" ./packaging
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go test -c -o "$releases/tests/identity" ./internal/identity

debian=debian:13-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
rocky=rockylinux/rockylinux:9-ubi-init@sha256:1b05109335cb9e32c2f72ee55040d4c4a42673193eaa6e5c8bb133e5fb4f52ee
docker build -q -t horizon-agent-test-deb - > /dev/null <<IMAGE
FROM $debian
RUN apt-get update -qq && apt-get install -yqq --no-install-recommends systemd passwd binutils gpg gpg-agent > /dev/null
CMD ["/lib/systemd/systemd"]
IMAGE

signed_deb='export GNUPGHOME=$(mktemp -d) && gpg -q --import /releases/package.asc && cd $(mktemp -d) &&
  ar x /releases/1.0.0/horizon-agent_1.0.0_amd64.deb && cat debian-binary control.tar.* data.tar.* | gpg --verify _gpgorigin -'
signed_rpm='rpm --import /releases/package.asc && rpm -Kv /releases/1.0.0/horizon-agent-1.0.0-1.x86_64.rpm | tee /dev/stderr |
  grep -q "Signature.*OK"'

try() {
  local name=horizon-agent-test-$1-$$ status=0
  docker run -d --rm --privileged --name "$name" --tmpfs /run --tmpfs /tmp:exec -v "$releases:/releases:ro" "$2" > /dev/null
  docker exec "$name" sh -c 'for i in $(seq 100); do systemctl list-units > /dev/null 2>&1 && exit; sleep 0.2; done; exit 1' || status=1
  docker exec "$name" sh -c "$3" || status=1
  docker exec "$name" /releases/tests/identity -test.v -test.run '^TestRootBecomes' || status=1
  docker exec -e HORIZON_AGENT_TEST_PACKAGES=/releases "$name" /releases/tests/packaging -test.v || status=1
  docker rm -f "$name" > /dev/null
  return $status
}
logs=$(mktemp -d)
try deb horizon-agent-test-deb "$signed_deb" > "$logs/deb" 2>&1 & deb=$!
try rpm "$rocky" "$signed_rpm" > "$logs/rpm" 2>&1 & rpm=$!
status=0
wait $deb || status=1
wait $rpm || status=1
for kind in deb rpm; do echo "== $kind"; cat "$logs/$kind"; done
# A test that is skipped counts as passed, so it would hide that nothing was installed.
if grep -q -- '--- SKIP' "$logs"/*; then echo "a test was skipped"; status=1; fi
rm -r "$logs"
exit $status
