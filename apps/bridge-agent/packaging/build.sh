#!/usr/bin/env bash
# The static binaries of a release, and the licences of what is in them.
#   packaging/build.sh <version> <folder>
# RELEASE_PUBLIC_KEY: the PEM file of the key that signs releases. The binaries take updates of that key only.
set -euo pipefail
cd "$(dirname "$0")/.."
version=$1 out=$2
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "a version is MAJOR.MINOR.PATCH, not $version" >&2; exit 1; }
mkdir -p "$out"
key=$(base64 -w0 < "$RELEASE_PUBLIC_KEY")
flags="-s -w -X main.version=$version"
flags+=" -X github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/update.ReleaseKey=$key"
for target in linux/amd64 linux/arm64 windows/amd64; do
  os=${target%/*} arch=${target#*/} ext=
  if [ "$os" = windows ]; then ext=.exe; fi
  CGO_ENABLED=0 GOOS=$os GOARCH=$arch go build -trimpath -ldflags "$flags" -o "$out/horizon-agent-$os-$arch$ext" ./cmd/horizon-agent
done
go run ./tools/notices > "$out/THIRD_PARTY_NOTICES.txt"
