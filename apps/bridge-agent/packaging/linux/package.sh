#!/usr/bin/env bash
# The .deb and .rpm packages, from the binaries that packaging/build.sh made in <folder>.
#   packaging/linux/package.sh <version> <folder>
# PACKAGE_KEY_FILE: the OpenPGP secret key that signs them, and NFPM_PASSPHRASE its passphrase. Without it they have no
# signature of their own.
set -euo pipefail
cd "$(dirname "$0")/../.."
export VERSION=$1 PACKAGE_KEY_FILE=${PACKAGE_KEY_FILE:-} NOTICES=$2/THIRD_PARTY_NOTICES.txt
nfpm=github.com/goreleaser/nfpm/v2/cmd/nfpm@v2.49.2
for ARCH in amd64 arm64; do
  export ARCH BINARY=$2/horizon-agent-linux-$ARCH
  for packager in deb rpm; do
    go run "$nfpm" package --config packaging/linux/nfpm.yaml --packager $packager --target "$2"
  done
done
